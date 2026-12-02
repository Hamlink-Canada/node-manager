from asterisk_node_manager.asterisk_config import (
    SECRET_VALUE,
    is_secret_key,
    parse_config,
)
from asterisk_node_manager.structured_config import parse_extension_rule, parse_module_directive


def test_parse_config_keeps_sections_comments_and_unparsed_lines():
    values, preserved = parse_config(
        "rpt.conf",
        "; global comment\n[general]\nbindport = 4569\n\n[1234]\nrxchannel=SimpleUSB/1234\ncustom syntax\n",
    )

    assert values == {"general": {"bindport": "4569"}, "1234": {"rxchannel": "SimpleUSB/1234"}}
    assert preserved[""] == ["; global comment"]
    assert preserved["general"] == [""]
    assert preserved["1234"] == ["custom syntax"]


def test_unknown_file_does_not_parse_key_value_lines():
    values, preserved = parse_config("outside.conf", "[x]\nkey=value\n")
    assert values == {"x": {}}
    assert preserved["x"] == ["key=value"]


def test_secret_detection_covers_password_tokens_and_credentials():
    assert is_secret_key("registerpassword")
    assert is_secret_key("api_key")
    assert is_secret_key("auth-token")
    assert is_secret_key("register")
    assert not is_secret_key("callerid")
    assert SECRET_VALUE == "[hidden]"


def test_parser_preserves_repeated_directives_inherited_headers_and_inline_comments():
    values, preserved = parse_config(
        "extensions.conf",
        "[internal](base)\nexten => 100,1,Answer()\nsame => n,Hangup()\n",
    )
    assert "internal(base)" in values
    assert values["internal(base)"] == {}
    assert preserved["internal(base)"] == ["exten => 100,1,Answer()", "same => n,Hangup()"]

    rpt, lines = parse_config("rpt.conf", "[1234]\nhangtime = 2000 ; squelch tail\n")
    assert rpt["1234"]["hangtime"] == "2000"
    assert lines["1234"] == ["; squelch tail"]

    rpt, lines = parse_config("rpt.conf", "[1234]\nhangtime=1200;inline note\n")
    assert rpt["1234"]["hangtime"] == "1200"
    assert lines["1234"] == [";inline note"]

    iax, directives = parse_config("iax.conf", "[general]\nregister => user:one@host\nregister => user:two@host\n")
    assert iax["general"] == {}
    assert directives["general"] == ["register => user:one@host", "register => user:two@host"]


def test_literal_hash_in_value_is_not_an_inline_comment():
    values, preserved = parse_config("iax.conf", '[test]\ncallerid = "Repeater #1"\n')
    assert values == {"test": {"callerid": '"Repeater #1"'}}
    assert preserved["test"] == []


def test_hash_prefixed_asterisk_include_directives_are_recognized():
    from asterisk_node_manager.asterisk_config import is_asterisk_include

    assert is_asterisk_include('#include "extra.conf"')
    assert is_asterisk_include('  #tryinclude "optional.conf"')
    assert not is_asterisk_include("# a comment")


def test_module_load_directives_are_preserved_as_repeated_lines():
    values, lines = parse_config(
        "modules.conf",
        "[modules]\nload = app_rpt.so\nload = chan_simpleusb.so\nnoload = chan_usbradio.so\n",
    )
    assert values == {"modules": {}}
    assert lines["modules"] == ["load = app_rpt.so", "load = chan_simpleusb.so",
                                 "noload = chan_usbradio.so"]


def test_allow_and_disallow_codec_directives_keep_their_source_order():
    values, lines = parse_config(
        "iax.conf",
        "[general]\nallow = all\ndisallow = all\nallow = ulaw\n",
    )
    assert values == {"general": {}}
    assert lines["general"] == [
        "allow = all", "disallow = all", "allow = ulaw",
    ]


def test_structured_directives_ignore_indentation_and_keep_nested_arguments():
    assert parse_module_directive("  require => app_rpt.so ; built in") == ("require", "app_rpt.so")
    assert parse_extension_rule(
        "\tsame => n,NoOp(Connect from ${CALLERID(num)} to ${EXTEN}, channel ${CHANNEL(channeltype)})"
    ) == {
        "directive": "same", "extension": None, "priority": "n", "application": "NoOp",
        "arguments": "Connect from ${CALLERID(num)} to ${EXTEN}, channel ${CHANNEL(channeltype)}",
    }


def test_manager_parser_keeps_interleaved_deny_and_permit_rules_in_order():
    rules = [
        "deny = 0.0.0.0/0",
        "permit => 192.0.2.0/24 ; office network",
        "deny = 192.0.2.128/25",
        "permit = 192.0.2.150/32",
    ]
    values, preserved = parse_config(
        "manager.conf", "\n".join(["[operator]", "read = system", *rules]),
    )

    assert values == {"operator": {"read": "system"}}
    assert preserved == {"operator": rules}
