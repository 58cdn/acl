import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from common import ROOT, load, validate_rules, UniqueLoader
from prepare_template import choose, prepare
from build_private import legacy_overlay
from sync_rules import sync
from validate import validate, route_domain
import yaml


class Regressions(unittest.TestCase):
    def test_bad_downloads(self):
        for data in (b"", b"# comments only", b"<html>bad gateway</html>", b"DOMAIN", b"IP-CIDR,999.0.0.0/8", b"DOMAIN,test.com,DIRECT", b"MATCH,DIRECT"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                validate_rules(data)

    def test_duplicate_yaml(self):
        with self.assertRaises(ValueError):
            yaml.load("dns: {}\ndns: {}", Loader=UniqueLoader)

    def test_endpoint_failure_and_recovery(self):
        groups = [{"name": x, "url": x} for x in ("cf", "google", "china")]
        chosen, failed = choose(groups, lambda url: url == "china")
        self.assertEqual(chosen, "china")
        self.assertEqual(len(failed), 2)
        with self.assertRaisesRegex(ValueError, "ALL probe endpoints failed"):
            choose(groups, lambda url: False)
        def unavailable(url):
            raise TimeoutError()
        with self.assertRaisesRegex(ValueError, "ALL probe endpoints failed"):
            choose(groups, unavailable)

    def test_ipv6_and_private_composition(self):
        config = prepare(load(ROOT / "config/Clash.ini"), private=True, ipv6=True)
        self.assertTrue(config["dns"]["ipv6"] and config["ipv6"])
        self.assertEqual(config["dns"]["nameserver-policy"]["+.git.yun"], "system")
        self.assertLess(config["rules"].index("DOMAIN,ssh.git.yun,DIRECT"), config["rules"].index("MATCH,漏网之鱼"))
        validate(config)

    def test_ipv6_pool_removed_when_disabled(self):
        base = prepare(load(ROOT / "config/Clash.ini"), ipv6=True)
        self.assertEqual(base["dns"]["fake-ip-range6"], "fc00::/18")
        disabled = prepare(base, ipv6=False)
        self.assertFalse(disabled["ipv6"])
        self.assertNotIn("fake-ip-range6", disabled["dns"])

    def test_tailscale_policy_survives_generation_and_keeps_existing_tun_routes(self):
        base = load(ROOT / "config/Clash.ini")
        existing_route = "192.0.2.0/24"
        base["tun"] = {"enable": False, "route-exclude-address": [existing_route]}
        private = prepare(base, private=True)
        for config in (base, private):
            self.assertEqual(route_domain(config, "device.tailnet.ts.net"), "DIRECT")
            self.assertEqual(config["dns"]["nameserver-policy"]["+.ts.net"], [
                "udp://100.100.100.100:53#Tailscale", "100.100.100.100",
            ])
            self.assertEqual(config["dns"]["fake-ip-filter"].count("+.ts.net"), 1)
        self.assertEqual(private["tun"], {
            "enable": False,
            "route-exclude-address": [existing_route, "100.64.0.0/10", "fd7a:115c:a1e0::/48"],
        })

    def test_legacy_overlay_preserves_base_and_literal_policy_keys(self):
        canonical = load(ROOT / "config/private.override.yaml")
        legacy = legacy_overlay(canonical)
        self.assertNotIn("fake-ip-filter", legacy["dns"])
        self.assertEqual(legacy["dns"]["fake-ip-filter+"], canonical["dns"]["fake-ip-filter"])
        self.assertEqual(legacy["dns"]["nameserver-policy"]["+.git.yun"], "system")
        canonical["dns"]["nameserver-policy"]["+.git.yun"] = ["system"]
        legacy = legacy_overlay(canonical)
        self.assertEqual(legacy["dns"]["nameserver-policy"]["<+.git.yun>"], ["system"])
        self.assertNotIn("+.git.yun", legacy["dns"]["nameserver-policy"])

    def test_foreign_dns_cannot_bypass_proxy(self):
        config = load(ROOT / "config/Clash.ini")
        config["dns"]["fallback"][0] = "https://1.1.1.1/dns-query"
        with self.assertRaisesRegex(AssertionError, "proxy-only"):
            validate(config)

    def test_no_empty_subscription(self):
        config = load(ROOT / "config/Clash.private.yaml")
        config["proxies"] = []
        with self.assertRaisesRegex(AssertionError, "empty subscription"):
            validate(config, generated=True)

    def test_custom_private_override_precedes_match(self):
        overlay = copy.deepcopy(load(ROOT / "config/private.override.yaml"))
        overlay["+rules"].insert(1, "DOMAIN,sample.private.example,DIRECT")
        config = prepare(load(ROOT / "config/Clash.ini"), private=True, overlay=overlay)
        self.assertEqual(route_domain(config, "sample.private.example"), "DIRECT")
        self.assertEqual(config["rules"][1], "DOMAIN,sample.private.example,DIRECT")

    def test_failure_leaves_all_old_snapshots(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "rules/providers").mkdir(parents=True)
            (root / "rules/sources.json").write_text(json.dumps({name: f"https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/{name}.list" for name in ("A", "B")}))
            for name in ("A", "B"):
                (root / f"rules/providers/{name}.list").write_bytes(b"DOMAIN,old.example\n")
            def fetch(url):
                return b"DOMAIN,new.example\n" if "/A.list" in url else b"<html>error</html>"
            with self.assertRaises(ValueError):
                sync(root=root, fetch=fetch, revision="a" * 40)
            for name in ("A", "B"):
                self.assertEqual((root / f"rules/providers/{name}.list").read_bytes(), b"DOMAIN,old.example\n")

    def test_unknown_url_regex_requires_review(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "rules").mkdir()
            (root / "rules/sources.json").write_text(json.dumps({"A": "https://raw.githubusercontent.com/ACL4SSR/ACL4SSR/master/Clash/A.list"}))
            with self.assertRaisesRegex(ValueError, "new unsupported rule requires review"):
                sync(root=root, fetch=lambda _: b"DOMAIN,example.com\nURL-REGEX,new-pattern\n", revision="a" * 40)
            self.assertFalse((root / "rules/providers/A.list").exists())


if __name__ == "__main__":
    unittest.main()
