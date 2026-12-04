"""The always-on Telegram listener: brief connection resets are warnings, a bot that stays down is an error."""
import logging

from jobalerts import listener, profiles, telegram


def test_a_brief_reset_is_a_warning_and_a_long_outage_an_error(con, monkeypatch, caplog):
    bot = profiles.all_bots()[0]
    monkeypatch.setattr(listener, "_ready", lambda b: True)
    clock = [1000.0]
    monkeypatch.setattr(listener.time, "monotonic", lambda: clock[0])
    lst = listener.Listener()
    calls = []

    def collect(con, wait, bot):
        calls.append(clock[0])
        if len(calls) == 1:
            clock[0] += 30
            raise ConnectionResetError("reset by the remote host")   # 30 s after a good start
        if len(calls) == 2:
            clock[0] += listener.DOWN_AFTER_S
            raise ConnectionResetError("reset by the remote host")   # still down 10 minutes later
        lst.stop.set()
        return {}

    monkeypatch.setattr(telegram, "collect_updates", collect)
    monkeypatch.setattr(lst.stop, "wait", lambda s=None: None)
    with caplog.at_level(logging.WARNING, logger="jobalerts.listener"):
        lst._poll_loop(bot.id)
    levels = [r.levelno for r in caplog.records if "Telegram listener" in r.getMessage()]
    assert levels == [logging.WARNING, logging.ERROR]
    assert bot.id not in lst.errors  # the last poll worked
