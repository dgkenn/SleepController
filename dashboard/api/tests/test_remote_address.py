"""GET /remote-address: the box's funnel address for the app, from the watchdog's funnel.url."""
from app import main


def test_reads_the_funnel_file(tmp_path):
    (tmp_path / "funnel.url").write_text("https://box-name.tail1234.ts.net\n", encoding="ascii")
    assert main.remote_address(str(tmp_path)) == "https://box-name.tail1234.ts.net/api"


def test_nothing_or_anything_else_is_none(tmp_path):
    assert main.remote_address(str(tmp_path)) is None
    (tmp_path / "funnel.url").write_text("http://192.168.1.5:3000", encoding="ascii")
    assert main.remote_address(str(tmp_path)) is None


def test_the_route_answers(auth_client):
    r = auth_client.get("/remote-address")
    assert r.status_code == 200 and "remote_url" in r.json()
