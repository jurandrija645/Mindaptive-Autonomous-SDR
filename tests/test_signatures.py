from app import db, signatures, smartlead


def _setup(monkeypatch, tmp_path, name):
    monkeypatch.setattr(db.settings, "db_path", str(tmp_path / "t.db"), raising=False)
    db.init_db()
    monkeypatch.setattr(signatures, "_podcast_campaigns", {})
    monkeypatch.setattr(signatures, "_email_to_file", {"a@x.com": "andrew.html", "m@x.com": "mia.html"})
    monkeypatch.setattr(smartlead, "get_campaign", lambda cid: {"name": name})


def test_podcast_campaign_signs_as_the_good_part(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, "US Podcast Shorts A")
    html = signatures.get_signature_html("a@x.com", 987654321)
    assert "Founder @ The Good Part" in html and "sig-logo.png" in html
    assert "www.mindaptive.ai" not in html and "30min" not in html


def test_website_campaign_keeps_mindaptive(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, "UK R1")
    assert "Founder @ Mindaptive" in signatures.get_signature_html("a@x.com", 987654321)
    assert "Founder @ Mindaptive" in signatures.get_signature_html("a@x.com")


def test_persona_without_podcast_signature_keeps_its_own(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, "US Podcast Shorts A")
    assert "Good Part" not in signatures.get_signature_html("m@x.com", 987654321)


def test_campaign_decides_for_a_stored_signature(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, "Podcast Shorts - EN - A")
    assert "The Good Part" in signatures.for_draft("<p>Founder @ Mindaptive</p>", "a@x.com", 1)
    assert signatures.for_draft("<p>stored</p>", "", 1) == "<p>stored</p>"
    _setup(monkeypatch, tmp_path, "UK R1")
    assert signatures.for_draft("<p>stored</p>", "a@x.com", 2) == "<p>stored</p>"
    assert "Founder @ Mindaptive" in signatures.for_draft(None, "a@x.com", 2)
