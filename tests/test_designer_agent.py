from unittest import TestCase
from unittest.mock import Mock

from otk_1c.errors import InfraError
from otk_1c.probes.designer_agent import _reply, _Session


class ShellTests(TestCase):
    def test_fragmented_prompt(self):
        channel = Mock()
        channel.recv.side_effect = [b"OK\r\n", b"design", b"er> "]
        self.assertEqual(_reply(channel, 2), "OK")

    def test_truncated_reply_blocks(self):
        channel = Mock()
        channel.recv.side_effect = [b"partial", b""]
        with self.assertRaises(InfraError):
            _reply(channel, 2)

    def test_failed_load_disconnects(self):
        session = Mock()
        session.command.side_effect = ["ok", ValueError("load"), "ok"]
        with self.assertRaises(ValueError):
            _Session.change(session, "load", "check")
        self.assertEqual([x.args[0] for x in session.command.call_args_list],
                         ["common connect-ib", "load", "common disconnect-ib"])

    def test_prompt_without_success_blocks(self):
        session = Mock()
        session.channel.recv.return_value = b"error\r\ndesigner> "
        with self.assertRaises(InfraError):
            _Session.command(session, "load")

    def test_disconnect_failure_blocks(self):
        session = Mock()
        session.command.side_effect = ["ok", "ok", ValueError("disconnect")]
        with self.assertRaises(ValueError):
            _Session.change(session, "load", "check")
