"""``user_units``: how a command and an environment are written into a systemd user service.

systemd expands ``%`` specifiers and ``$VAR`` in ``ExecStart=`` even inside double quotes, so a word that holds one must
be written doubled, or the timer runs a different path than the one the module checked.
"""

import unittest

from ubuntu_tweaks.user_units import TimerUnits, environment_line, exec_argument


class ExecArgument(unittest.TestCase):
    def test_a_plain_path_is_written_as_it_is(self) -> None:
        self.assertEqual(exec_argument("/opt/ubuntu-tweaks/modules/x/x"), "/opt/ubuntu-tweaks/modules/x/x")

    def test_a_dollar_is_doubled_so_systemd_does_not_expand_it(self) -> None:
        self.assertEqual(exec_argument("/home/u/a$b/x"), '"/home/u/a$$b/x"')
        self.assertEqual(exec_argument("${HOME}"), '"$${HOME}"')

    def test_a_percent_is_doubled_and_quotes_and_backslashes_are_escaped(self) -> None:
        self.assertEqual(exec_argument("50%"), '"50%%"')
        self.assertEqual(exec_argument('a "b" \\c'), '"a \\"b\\" \\\\c"')

    def test_a_control_character_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            exec_argument("a\nb")


class EnvironmentLine(unittest.TestCase):
    def test_the_assignment_is_quoted_whole_with_json_quotes_escaped(self) -> None:
        self.assertEqual(environment_line("X", '{"a":"b"}'), 'Environment="X={\\"a\\":\\"b\\"}"')

    def test_a_percent_is_doubled_and_a_dollar_is_left_alone(self) -> None:
        self.assertEqual(environment_line("X", "100%$HOME"), 'Environment="X=100%%$HOME"')

    def test_a_bad_name_or_a_newline_is_refused(self) -> None:
        for name, value in (("a b", "x"), ("1x", "x"), ("X", "a\nb")):
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                environment_line(name, value)


class TimerUnitsText(unittest.TestCase):
    def test_the_environment_lines_come_before_exec_start(self) -> None:
        units = TimerUnits("x", "d", ("/bin/x", "run"), ("OnCalendar=daily",), (("A", "1"), ("B", "2")))
        service = units.service_text()
        self.assertIn('Type=oneshot\nEnvironment="A=1"\nEnvironment="B=2"\nExecStart=/bin/x run\n', service)

    def test_without_an_environment_the_service_is_as_before(self) -> None:
        self.assertNotIn("Environment", TimerUnits("x", "d", ("/bin/x",), ()).service_text())


if __name__ == "__main__":
    unittest.main()
