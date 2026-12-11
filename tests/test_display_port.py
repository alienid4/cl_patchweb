"""V3.002：同主機同弱點不同埠，畫面與信件的主機要帶埠號才分得出來。"""
from types import SimpleNamespace as NS

from webvuln.query import display_host


def test_port_appended():
    assert display_host(NS(host="10.1.1.1", raw={"Port": 443})) == "10.1.1.1:443"
    assert display_host(NS(host="10.1.1.1", raw={"Port": 8443.0})) == "10.1.1.1:8443"
    assert display_host(NS(host="10.1.1.1", raw={"Destination Port": "22"})) == "10.1.1.1:22"


def test_no_port_unchanged():
    for raw in ({}, {"Port": 0}, {"Port": ""}, {"Port": None}, {"Port": "N/A"}, None):
        assert display_host(NS(host="10.1.1.1", raw=raw)) == "10.1.1.1"


def test_ipv6_and_asset_fallback():
    assert display_host(NS(host="fe80::1", raw={"Port": 80})) == "fe80::1 port 80"
    assert display_host(NS(host=None, raw={"資產名稱": "官網", "Port": 443})) == "官網"
