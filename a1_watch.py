#!/usr/bin/env python3
"""Keep trying to launch Always Free VMs in OCI until Oracle has capacity.

Targets (config "targets") are tried one after another every round: for example
an AMD Micro VM and an Arm A1 Flex VM. A target is skipped once a live
instance with its display name exists. A launched VM gets `user_data` that
starts a CPU keep-busy service on first boot (see cloud-init-keepalive.yaml), so
it is never idle.

Every attempt is logged. Notifications go to ntfy (and optionally Telegram,
Discord and a healthchecks.io dead-man's-switch URL). Errors that retrying
cannot fix are reported (at most once an hour each) and the loop goes on slowly.
After all targets exist the script sends reminder alerts, then exits 0.
Exit codes: 0 done, 2 bad config.
"""
import argparse
import base64
import json
import logging
import logging.handlers
import os
import random
import sys
import time
import urllib.parse
import urllib.request

import oci

LIVE_STATES = {"PROVISIONING", "RUNNING", "STARTING", "STOPPING", "STOPPED"}
log = logging.getLogger("a1")
UA = {"User-Agent": "a1-watch/3.0"}


def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    for key in ("compartment_id", "availability_domain", "subnet_id",
                "ssh_public_key_file", "targets"):
        if key not in cfg:
            print("config is missing %r" % key, file=sys.stderr)
            sys.exit(2)
    defaults = {
        "interval_seconds": 120, "auth": "config_file",
        "oci_config_file": "~/.oci/config", "oci_profile": "DEFAULT",
        "log_file": "", "heartbeat_hours": 24,
        "repeat_minutes": 15, "repeat_count": 192,
        "ntfy_topic": "", "ntfy_server": "https://ntfy.sh",
        "telegram_bot_token": "", "telegram_chat_id": "",
        "discord_webhook_url": "", "healthchecks_url": "",
    }
    for k, v in defaults.items():
        cfg.setdefault(k, v)
    for t in cfg["targets"]:
        t.setdefault("boot_volume_gb", 50)
        t.setdefault("user_data_file", "")
    return cfg


def setup_logging(cfg):
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    if cfg["log_file"]:
        fh = logging.handlers.RotatingFileHandler(
            cfg["log_file"], maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)


class Notifier:
    def __init__(self, cfg):
        self.cfg = cfg
        self.last = {}

    def _post(self, url, data, headers):
        h = dict(UA)
        h.update(headers)
        req = urllib.request.Request(url, data=data, headers=h, method="POST")
        urllib.request.urlopen(req, timeout=15).close()

    def send(self, title, text, priority="default", tags="", key=None, min_gap=0):
        if key:
            now = time.time()
            if now - self.last.get(key, 0) < min_gap:
                return
            self.last[key] = now
        c = self.cfg
        if c["ntfy_topic"]:
            try:
                self._post(c["ntfy_server"].rstrip("/") + "/" + c["ntfy_topic"],
                           text.encode("utf-8"),
                           {"Title": title, "Priority": priority, "Tags": tags})
            except Exception as e:
                log.warning("ntfy failed: %s", e)
        if c["telegram_bot_token"] and c["telegram_chat_id"]:
            try:
                body = urllib.parse.urlencode(
                    {"chat_id": c["telegram_chat_id"], "text": title + "\n" + text}).encode()
                self._post("https://api.telegram.org/bot%s/sendMessage" % c["telegram_bot_token"],
                           body, {})
            except Exception as e:
                log.warning("telegram failed: %s", e)
        if c["discord_webhook_url"]:
            try:
                body = json.dumps({"content": "**%s**\n%s" % (title, text)}).encode()
                self._post(c["discord_webhook_url"], body, {"Content-Type": "application/json"})
            except Exception as e:
                log.warning("discord failed: %s", e)

    def ping(self, fail=False):
        url = self.cfg["healthchecks_url"]
        if not url:
            return
        try:
            req = urllib.request.Request(url + ("/fail" if fail else ""), headers=UA)
            urllib.request.urlopen(req, timeout=15).close()
        except Exception as e:
            log.warning("healthchecks ping failed: %s", e)


def make_clients(cfg):
    if cfg["auth"] == "instance_principal":
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
        base = {"region": signer.region}
        return (oci.core.ComputeClient(base, signer=signer),
                oci.core.VirtualNetworkClient(base, signer=signer))
    oci_cfg = oci.config.from_file(cfg["oci_config_file"], cfg["oci_profile"])
    return oci.core.ComputeClient(oci_cfg), oci.core.VirtualNetworkClient(oci_cfg)


def existing_instance(compute, cfg, name):
    for inst in compute.list_instances(cfg["compartment_id"], display_name=name).data:
        if inst.lifecycle_state in LIVE_STATES:
            return inst
    return None


def launch(compute, cfg, target, shape):
    with open(cfg["ssh_public_key_file"], encoding="utf-8") as f:
        metadata = {"ssh_authorized_keys": f.read().strip()}
    if target["user_data_file"]:
        with open(target["user_data_file"], "rb") as f:
            metadata["user_data"] = base64.b64encode(f.read()).decode()
    kwargs = {}
    if "ocpus" in shape:
        kwargs["shape_config"] = oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=shape["ocpus"], memory_in_gbs=shape["memory_gb"])
    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=cfg["compartment_id"],
        availability_domain=cfg["availability_domain"],
        display_name=target["display_name"],
        shape=shape["shape"],
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=target["image_id"], boot_volume_size_in_gbs=target["boot_volume_gb"]),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=cfg["subnet_id"], assign_public_ip=True),
        metadata=metadata, **kwargs)
    return compute.launch_instance(details).data


def public_ip(compute, network, cfg, inst):
    try:
        running = oci.wait_until(compute, compute.get_instance(inst.id),
                                 "lifecycle_state", "RUNNING",
                                 max_wait_seconds=900).data
        att = compute.list_vnic_attachments(cfg["compartment_id"],
                                            instance_id=running.id).data[0]
        return network.get_vnic(att.vnic_id).data.public_ip
    except Exception as e:
        log.warning("could not read the public IP yet: %s", e)
        return "unknown (check the Oracle console)"


def label_of(shape):
    if "ocpus" in shape:
        return "%s %sx%sGB" % (shape["shape"].split(".")[-1], shape["ocpus"], shape["memory_gb"])
    return shape["shape"].split(".")[-1]


def attempt(compute, cfg, target, shape, n):
    """Return (kind, detail, instance). kind: launched capacity ratelimit transient fatal."""
    tag = "%s/%s" % (target["display_name"], label_of(shape))
    try:
        inst = launch(compute, cfg, target, shape)
        log.info("attempt=%d target=%s result=LAUNCHED id=%s", n, tag, inst.id)
        return "launched", tag, inst
    except oci.exceptions.ServiceError as e:
        msg = (e.message or "").replace("\n", " ")
        req = getattr(e, "request_id", "") or ""
        if e.status == 500 and "capacity" in msg.lower():
            kind = "capacity"
        elif e.status == 429:
            kind = "ratelimit"
        elif e.status >= 500 or e.status == 409:
            kind = "transient"
        else:
            kind = "fatal"
        log.info("attempt=%d target=%s result=%s http=%s code=%s msg=%r req=%s",
                 n, tag, kind.upper(), e.status, e.code, msg, req)
        return kind, "%s: %s %s %s" % (tag, e.status, e.code, msg), None
    except Exception as e:
        log.info("attempt=%d target=%s result=TRANSIENT error=%r", n, tag, e)
        return "transient", "%s: %r" % (tag, e), None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--dry-run", action="store_true",
                    help="check login and existing instances, launch nothing")
    ap.add_argument("--run-for", type=int, default=0, metavar="SECONDS",
                    help="one-shot mode for GitHub Actions: keep trying this long, then exit")
    ap.add_argument("--result-dir", default="",
                    help="with --run-for: write launched.txt (new servers) and all_done here")
    ap.add_argument("--test-notify", action="store_true",
                    help="send one test notification on every configured channel and exit")
    args = ap.parse_args()
    cfg = load_config(args.config)
    setup_logging(cfg)
    note = Notifier(cfg)

    if args.test_notify:
        note.send("A1 watcher test", "If you can read this, notifications work.",
                  priority="high", tags="white_check_mark")
        return 0

    clients = None
    attempts = 0
    started = time.time()
    last_hb = started
    last_result = "no attempt yet"
    first_report = bool(args.run_for)  # one-shot runs stay quiet unless something happens
    deadline = time.time() + args.run_for if args.run_for else 0
    fatal_seen = False
    launched_now = []
    done = {}       # display_name -> text for the reminders
    reminders = {}  # display_name -> [count, last_sent]
    log.info("watcher started: targets %s, every ~%ss",
             [t["display_name"] for t in cfg["targets"]], cfg["interval_seconds"])

    while True:
        wait = cfg["interval_seconds"]
        try:
            if clients is None:
                clients = make_clients(cfg)
            compute, network = clients
            pending = []
            for target in cfg["targets"]:
                name = target["display_name"]
                if name in done:
                    continue
                found = existing_instance(compute, cfg, name)
                if found:
                    done[name] = "%s already exists (%s)." % (name, found.lifecycle_state)
                    reminders[name] = [cfg["repeat_count"], time.time()]  # no reminders
                    log.info(done[name])
                    if not args.run_for:  # one-shot runs would repeat this every run
                        note.send("Watcher: %s exists" % name, done[name],
                                  priority="high", tags="tada")
                else:
                    pending.append(target)
            if args.dry_run:
                log.info("dry run OK: login works, existing %s, would try %s",
                         sorted(done), [t["display_name"] for t in pending])
                return 0

            # Oracle often accepts only the first request of a run, so take turns
            # on which target and which size goes first (one step per 5 minutes).
            turn = int(time.time() // 300)
            if pending:
                k = turn % len(pending)
                pending = pending[k:] + pending[:k]
            stop_round = False
            for target in pending:
                if stop_round:
                    break
                k = (turn // 2) % len(target["shapes"])
                for shape in target["shapes"][k:] + target["shapes"][:k]:
                    attempts += 1
                    kind, detail, inst = attempt(compute, cfg, target, shape, attempts)
                    last_result = "%s (%s)" % (kind, detail)
                    if kind == "launched":
                        ip = public_ip(compute, network, cfg, inst)
                        log.info("public IP of %s: %s", target["display_name"], ip)
                        text = ("%s launched (%s). Public IP %s. It starts its "
                                "keep-busy service by itself." % (
                                    target["display_name"], detail, ip))
                        done[target["display_name"]] = text
                        reminders[target["display_name"]] = [0, 0]
                        note.send("SERVER READY: %s" % target["display_name"], text,
                                  priority="urgent", tags="rotating_light,tada")
                        reminders[target["display_name"]] = [1, time.time()]
                        # the public IP stays out of this line: Actions logs can be public
                        launched_now.append("%s (%s)" % (target["display_name"], detail))
                        break
                    if kind == "ratelimit":
                        wait = max(wait, 600)
                        stop_round = True
                        break
                    if kind == "fatal":
                        fatal_seen = True
                        note.send("Watcher: needs you", detail, priority="high",
                                  tags="warning", key="fatal:" + detail, min_gap=3600)
                        note.ping(fail=True)
                        wait = max(wait, 600)
                        break  # next target
            if pending and not first_report:
                first_report = True
                note.send("Watcher is running",
                          "First round done. Last result: %s" % last_result,
                          priority="default", tags="eyes")
            note.ping()
        except Exception as e:  # login or network trouble: report and keep going
            clients = None
            last_result = "error %r" % (e,)
            log.warning("loop error: %r", e)
            note.send("Watcher: error", repr(e), priority="high", tags="warning",
                      key="loop:" + type(e).__name__, min_gap=3600)
            wait = max(wait, 300)

        if args.run_for:
            all_done = len(done) == len(cfg["targets"])
            if args.result_dir:
                os.makedirs(args.result_dir, exist_ok=True)
                if launched_now:
                    with open(os.path.join(args.result_dir, "launched.txt"), "w") as f:
                        f.write("Launched: " + ", ".join(launched_now) + "\n")
                if all_done:
                    open(os.path.join(args.result_dir, "all_done"), "w").close()
            if all_done or time.time() + wait > deadline:
                return 3 if fatal_seen else 0
            time.sleep(wait * random.uniform(0.9, 1.1))
            continue

        # reminders for servers that were launched, until the repeat count is used up
        for name, text in done.items():
            cnt, last = reminders.get(name, [cfg["repeat_count"], 0])
            if cnt < cfg["repeat_count"] and time.time() - last >= cfg["repeat_minutes"] * 60:
                note.send("SERVER READY: %s" % name, text, priority="urgent",
                          tags="rotating_light,tada")
                reminders[name] = [cnt + 1, time.time()]
        if len(done) == len(cfg["targets"]) and all(
                reminders.get(n, [0])[0] >= cfg["repeat_count"] for n in done):
            log.info("all targets exist and reminders are finished. Exiting.")
            return 0

        if time.time() - last_hb > cfg["heartbeat_hours"] * 3600:
            last_hb = time.time()
            hours = (time.time() - started) / 3600
            note.send("Watcher still alive",
                      "%d tries in %.1f h. Have: %s. Last result: %s" % (
                          attempts, hours, sorted(done) or "nothing yet", last_result),
                      priority="low", tags="hourglass")
        time.sleep(wait * random.uniform(0.8, 1.2) if len(done) < len(cfg["targets"]) else 60)


if __name__ == "__main__":
    sys.exit(main())
