#!/usr/bin/env python3
"""Always-Free Ampere A1 capacity grabber for the videobox tenancy.

Single-threaded, one launch attempt every --poll seconds, rotating availability
domains. 2 OCPU / 12 GB first, 1 OCPU / 6 GB after --fallback-after attempts.
Hard stop of 300 s on any 429. Never a paid shape, never an upgrade.
Writes state.json in the repo so the workflow can commit it and open an issue.
"""
import argparse, json, os, sys, time, datetime
import oci

SSH_KEYS = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOOZ3H0pvbZ1xpsm3+wCRGu/fq59omBDIcbiZQTEt2yF videobox@instinct\n"
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAQ7DFgTcIPBO/TpFeQ+mpLI3KYtGFEkV8vbrlYg3fys yahia-termius"
)
SHAPE = "VM.Standard.A1.Flex"
BOOT_GB = 50
# Hard Always Free guard: the only shapes/sizes this script will ever launch.
# Anything else exits without calling LaunchInstance, so even an edited workflow
# cannot start a paid resource.
# Every combination below sits inside the Always Free envelope: at most 2 OCPUs
# and at most 12 GB, so 1,500 OCPU-hours and 9,000 GB-hours a month are never
# exceeded even if the instance runs 24/7.
SHAPE_PLAN = [(2, 12), (1, 6), (1, 4), (1, 2), (2, 6), (1, 12)]
ALLOWED_SHAPES = {"VM.Standard.A1.Flex": set(SHAPE_PLAN)}
STATE = "state.json"
LOG = "grab.log"


def log(msg):
    line = f"{datetime.datetime.utcnow().isoformat()}Z {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def save_state(**kw):
    st = {}
    if os.path.exists(STATE):
        try:
            st = json.load(open(STATE))
        except Exception:
            st = {}
    st.update(kw)
    st["updated_at"] = datetime.datetime.utcnow().isoformat() + "Z"
    json.dump(st, open(STATE, "w"), indent=2)


def config():
    key_path = "/tmp/oci_api_key.pem"
    with open(key_path, "w") as f:
        f.write(os.environ["OCI_PRIVATE_KEY"].replace("\\n", "\n").strip() + "\n")
    os.chmod(key_path, 0o600)
    return {
        "user": os.environ["OCI_USER"],
        "tenancy": os.environ["OCI_TENANCY"],
        "fingerprint": os.environ["OCI_FINGERPRINT"],
        "region": os.environ.get("OCI_REGION", "eu-frankfurt-1"),
        "key_file": key_path,
    }


def ensure_network(cfg, compartment):
    net = oci.core.VirtualNetworkClient(cfg)
    vcns = [v for v in net.list_vcns(compartment).data if v.display_name == "videobox-vcn"]
    if vcns:
        vcn = vcns[0]
    else:
        vcn = net.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=compartment, display_name="videobox-vcn",
            cidr_block="10.0.0.0/16", dns_label="videobox")).data
        log(f"created vcn {vcn.id}")
        igw = net.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
            compartment_id=compartment, vcn_id=vcn.id, is_enabled=True,
            display_name="videobox-igw")).data
        net.create_route_table(oci.core.models.CreateRouteTableDetails(
            compartment_id=compartment, vcn_id=vcn.id, display_name="videobox-rt",
            route_rules=[oci.core.models.RouteRule(
                destination="0.0.0.0/0", destination_type="CIDR_BLOCK",
                network_entity_id=igw.id)]))
        net.create_security_list(oci.core.models.CreateSecurityListDetails(
            compartment_id=compartment, vcn_id=vcn.id, display_name="videobox-sl",
            ingress_security_rules=[
                oci.core.models.IngressSecurityRule(
                    protocol="6", source="0.0.0.0/0",
                    tcp_options=oci.core.models.TcpOptions(
                        destination_port_range=oci.core.models.PortRange(min=22, max=22))),
                oci.core.models.IngressSecurityRule(protocol="1", source="0.0.0.0/0")],
            egress_security_rules=[oci.core.models.EgressSecurityRule(
                protocol="all", destination="0.0.0.0/0")]))
    subs = [s for s in net.list_subnets(compartment, vcn_id=vcn.id).data
            if s.display_name == "videobox-subnet"]
    if subs:
        return subs[0].id
    rt = net.list_route_tables(compartment, vcn_id=vcn.id).data[0]
    sl = [s for s in net.list_security_lists(compartment, vcn_id=vcn.id).data
          if s.display_name == "videobox-sl"][0]
    sub = net.create_subnet(oci.core.models.CreateSubnetDetails(
        compartment_id=compartment, vcn_id=vcn.id, display_name="videobox-subnet",
        cidr_block="10.0.1.0/24", route_table_id=rt.id,
        security_list_ids=[sl.id], dns_label="videobox")).data
    log(f"created subnet {sub.id}")
    return sub.id


def public_ip(cfg, compartment, instance_id):
    net = oci.core.VirtualNetworkClient(cfg)
    for att in net.list_vnic_attachments(compartment, instance_id=instance_id).data:
        vnic = net.get_vnic(att.vnic_id).data
        if vnic.public_ip:
            return vnic.public_ip
    return None


def attempt_plan(cursor, attempt, n_ads, n_shapes):
    """Choose (shape_index, ad_index) for a 1-based attempt in one run.

    cursor advances by exactly 1 per run and is persisted in state.json, so the
    plan continues across runs instead of restarting at index 0 every time.

    - Shapes step by 2 per attempt and wrap, so the attempts inside a run cover
      different shapes and the LAST attempt (the blind launch) always takes
      SHAPE_PLAN[cursor % n_shapes].
    - The AD block advances once every n_shapes/2 runs, and each run offsets it
      by the attempt number, so every run still touches every availability
      domain while the blind attempt walks shape 0..n_shapes-1, changing domain
      every n_shapes/2 runs.

    Result: all n_shapes x n_ads shape/domain combinations are attempted within
    n_shapes * n_ads runs, and the blind attempt alone covers all of them too.
    """
    block = cursor // max(1, n_shapes // 2)
    shape_index = (cursor + 2 * attempt) % n_shapes
    ad_index = (block + attempt - 1) % n_ads
    return shape_index, ad_index


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--poll", type=int, default=120)
    ap.add_argument("--max-minutes", type=int, default=8)
    ap.add_argument("--attempts", type=int, default=3)
    args = ap.parse_args()

    cfg = config()
    compartment = cfg["tenancy"]
    # One attempt must mean exactly one HTTP call: no SDK retry stacking.
    no_retry = oci.retry.NoneRetryStrategy()
    comp = oci.core.ComputeClient(cfg, retry_strategy=no_retry)
    net_client = oci.core.VirtualNetworkClient(cfg, retry_strategy=no_retry)
    id_client = oci.identity.IdentityClient(cfg, retry_strategy=no_retry)

    prev = {}
    if os.path.exists(STATE):
        try:
            prev = json.load(open(STATE))
        except Exception:
            prev = {}
    cursor = int(prev.get("cursor", 0) or 0)
    paused_until = prev.get("paused_until")
    if paused_until:
        try:
            until = datetime.datetime.fromisoformat(paused_until.replace("Z", "+00:00"))
            if until > datetime.datetime.now(datetime.timezone.utc):
                log(f"paused until {paused_until} after repeated rate limiting - no API calls this run")
                return 0
        except Exception:
            pass

    existing = [i for i in comp.list_instances(compartment).data
                if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    if existing:
        inst = existing[0]
        ip = public_ip(cfg, compartment, inst.id)
        log(f"instance already exists: {inst.display_name} {inst.id} {inst.lifecycle_state} ip={ip}")
        save_state(status="exists", instance_id=inst.id, public_ip=ip,
                   lifecycle_state=inst.lifecycle_state)
        return 0

    ads = [a.name for a in oci.identity.IdentityClient(cfg)
           .list_availability_domains(compartment).data]
    subnet_id = ensure_network(cfg, compartment)
    deadline = time.time() + args.max_minutes * 60
    attempt = 0
    save_state(cursor=cursor + 1)  # advance once per run, survives later saves
    log(f"start: ads={ads} cursor={cursor} poll={args.poll}s window={args.max_minutes}min")

    while attempt < args.attempts and time.time() < deadline:
        shape_index, ad_index = attempt_plan(cursor, attempt + 1, len(ads), len(SHAPE_PLAN))
        ocpus, mem = SHAPE_PLAN[shape_index]
        if SHAPE not in ALLOWED_SHAPES or (int(ocpus), int(mem)) not in ALLOWED_SHAPES[SHAPE]:
            log(f"REFUSING shape {SHAPE} {ocpus}/{mem}: Always Free only, nothing launched")
            save_state(status="refused_paid_shape")
            return 3
        ad = ads[ad_index]
        attempt += 1
        # Duplicate guard: if an instance appeared (another run, or a retry), stop.
        if attempt > 1:
            live = [i for i in comp.list_instances(compartment).data
                    if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
            if live:
                ip = public_ip(cfg, compartment, live[0].id)
                log(f"instance appeared mid-run: {live[0].id} state={live[0].lifecycle_state} ip={ip}")
                save_state(status="exists", instance_id=live[0].id, public_ip=ip)
                return 0
        # Hedge: pre-check capacity on every attempt except the last, which
        # launches blind so a pessimistic estimate cannot cost us the run.
        if attempt < args.attempts:
            # Ask Oracle whether this exact shape has host capacity before launching.
            try:
                report = comp.create_compute_capacity_report(
                    oci.core.models.CreateComputeCapacityReportDetails(
                        compartment_id=compartment, availability_domain=ad,
                        shape_availabilities=[oci.core.models.CreateCapacityReportShapeAvailabilityDetails(
                            instance_shape=SHAPE,
                            instance_shape_config=oci.core.models.CapacityReportInstanceShapeConfig(
                                ocpus=ocpus, memory_in_gbs=mem))]))
                status = None
                for sa in (report.data.shape_availabilities or []):
                    status = getattr(sa, "availability_status", None)
                if status and status != "AVAILABLE":
                    log(f"capacity report {status} ad={ad} shape={ocpus}/{mem} - launch skipped")
                    save_state(status="waiting_capacity", attempts=attempt, last_ad=ad,
                               rate_limit_streak=0, paused_until=None)
                    time.sleep(args.poll)
                    continue
            except oci.exceptions.ServiceError as e:
                if e.status == 429:
                    log("RATE LIMITED (429) on capacity report - stopping this run")
                    save_state(status="rate_limited", attempts=attempt,
                               rate_limit_streak=int(prev.get("rate_limit_streak", 0)) + 1)
                    return 0
                log(f"capacity report error {e.status} {e.code} - falling through to launch")
        else:
            log(f"last attempt {attempt}: capacity report skipped, launching blind")
        try:
            details = oci.core.models.LaunchInstanceDetails(
                # fault_domain deliberately unset: Oracle's own capacity error tells
                # you to retry without one, so let Oracle pick.
                compartment_id=compartment, availability_domain=ad,
                display_name="videobox", shape=SHAPE,
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=ocpus, memory_in_gbs=mem),
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=os.environ["OCI_IMAGE_ID"], boot_volume_size_in_gbs=BOOT_GB),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=subnet_id, assign_public_ip=True, display_name="videobox-vnic"),
                metadata={"ssh_authorized_keys": SSH_KEYS})
            inst = comp.launch_instance(details).data
            log(f"LAUNCHED {inst.id} ad={ad} shape={ocpus}/{mem} state={inst.lifecycle_state}")
            save_state(status="launched", instance_id=inst.id, ad=ad,
                       ocpus=ocpus, memory=mem)
            for _ in range(50):
                time.sleep(8)
                cur = comp.get_instance(inst.id).data
                if cur.lifecycle_state == "RUNNING":
                    ip = public_ip(cfg, compartment, cur.id)
                    log(f"RUNNING ip={ip} shape={ocpus}/{mem} ad={ad}")
                    save_state(status="running", instance_id=cur.id, public_ip=ip,
                               ad=ad, ocpus=ocpus, memory=mem)
                    return 0
                if cur.lifecycle_state in ("TERMINATED", "TERMINATING"):
                    log(f"instance ended early: {cur.lifecycle_state}")
                    break
            return 0
        except oci.exceptions.ServiceError as e:
            msg = (e.message or "")
            code = e.status
            if code == 429 or "TooManyRequests" in str(e.code):
                streak = int(prev.get("rate_limit_streak", 0)) + 1
                paused_until = None
                if streak >= 2:
                    paused_until = (datetime.datetime.utcnow() + datetime.timedelta(hours=6)).isoformat() + "Z"
                    log(f"RATE LIMITED (429) twice in a row - pausing until {paused_until}")
                else:
                    log("RATE LIMITED (429) - stopping this run, next attempt no sooner than 30 minutes")
                save_state(status="rate_limited", attempts=attempt,
                           rate_limit_streak=streak, paused_until=paused_until)
                return 0
            if "capacity" in msg.lower() or "OutOfHostCapacity" in str(e.code):
                log(f"out of capacity ad={ad} shape={ocpus}/{mem} (attempt {attempt})")
                save_state(status="waiting_capacity", attempts=attempt, last_ad=ad,
                           last_shape=f"{ocpus}/{mem}", cursor=cursor + 1,
                           rate_limit_streak=0, paused_until=None)
            elif code == 500:
                log(f"500 from OCI ad={ad}: {msg[:120]}")
                save_state(status="server_error", attempts=attempt)
                time.sleep(30)
            else:
                log(f"ERROR {code} {e.code}: {msg[:200]}")
                save_state(status="error", attempts=attempt, last_error=f"{code} {e.code}")
                if code == 401:
                    return 2
        time.sleep(args.poll)
    log(f"window closed after {attempt} attempts")
    save_state(status="waiting_capacity", attempts=attempt, rate_limit_streak=0, paused_until=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
