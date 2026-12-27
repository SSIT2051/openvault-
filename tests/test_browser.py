import time


def test_render_bails_out_when_another_render_holds_the_profile(monkeypatch):
    """Two Chromium instances on one profile wait forever; the second must skip."""
    from onionvault import browser as browser_mod

    monkeypatch.setattr(browser_mod, "_RENDER_LOCK_WAIT", 1)
    browser_mod._RENDER_LOCK.acquire()
    try:
        started = time.monotonic()
        assert browser_mod.render_dom("https://example.com", wait_ms=10, timeout=1) is None
        assert time.monotonic() - started < 20
    finally:
        browser_mod._RENDER_LOCK.release()


def test_a_small_ordinary_page_is_not_taken_for_a_challenge():
    from onionvault import browser as browser_mod

    assert browser_mod._challenged("<html><title>Example Domain</title>" + "x" * 2000 + "</html>") is False
    assert browser_mod._challenged("<html>Just a moment...</html>") is True
