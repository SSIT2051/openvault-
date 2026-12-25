def test_first_run_password_is_generated(state):
    state.settings.set("auth_password_hash", "")

    password = state.auth.ensure_password()
    assert len(password) >= 12
    assert state.auth.password_set() is True
    assert state.auth.check("admin", password) is True

    password_file = state.home / "admin_password.txt"
    assert password_file.read_text().strip().startswith("admin: ")
    assert oct(password_file.stat().st_mode)[-3:] == "600"

    assert state.auth.ensure_password() == ""
