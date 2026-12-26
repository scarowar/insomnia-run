from _cli_helper import invoke_cli


def test_version_flag():
    result = invoke_cli(["--version"])

    assert result.exit_code == 0
    assert "insomnia-run" in result.stdout


def test_short_version_flag():
    result = invoke_cli(["-v"])

    assert result.exit_code == 0
    assert "insomnia-run" in result.stdout
