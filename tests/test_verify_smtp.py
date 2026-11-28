"""operationsdo droplet verify smtp — skip without config; fail/ok from the on-droplet probe JSON."""
from operations.commands.verify_smtp import check_smtp
import operations.commands.verify_smtp as vs


class Conn:
    def __init__(self, probe_json, health="inbox|Up 3 months (healthy)"):
        self.p, self.h = probe_json, health
    def run(self, cmd, stream=True):
        if "docker ps" in cmd:
            return 0, self.h + "\n", ""
        return 0, self.p + "\n", ""


def test_skip_without_hostname():
    r = check_smtp({"DROPLET_IP": "1.2.3.4"}, Conn("{}"), None)
    assert r.skipped


def test_ok(monkeypatch):
    monkeypatch.setattr(vs, "_dns", lambda name, t: ["10 mx1.inbox.rent.example"] if t == "MX" else ["203.0.113.25"])
    cfg = {"DROPLET_IP": "203.0.113.25", "ACCEPTED_DOMAIN": "inbox.rent.example", "SMTP_BANNER_HOSTNAME": "mx1.inbox.rent.example"}
    r = check_smtp(cfg, Conn('{"ok": true, "problems": [], "cert_days_left": 53}'), None)
    assert r.passed and "53d" in r.message


def test_fail_on_cert_or_dns(monkeypatch):
    monkeypatch.setattr(vs, "_dns", lambda name, t: ["10 other.mx"] if t == "MX" else ["9.9.9.9"])
    cfg = {"DROPLET_IP": "203.0.113.25", "ACCEPTED_DOMAIN": "inbox.rent.example", "SMTP_BANNER_HOSTNAME": "mx1.inbox.rent.example"}
    r = check_smtp(cfg, Conn('{"ok": false, "problems": ["cert expires in 3d"], "cert_days_left": 3}', "inbox|Up (unhealthy)"), None)
    assert not r.passed and "cert expires" in r.message and "MX" in r.message and "unhealthy" in r.message
