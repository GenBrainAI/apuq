"""Static command help and explicitly registered topics; no state or credential reads."""
from __future__ import annotations

import argparse
import re
from functools import partial

from .out import EXIT_CODES, INTERRUPTED, NO, USAGE, CliError


class Formatter(argparse.RawTextHelpFormatter):
    """Purpose, usage, examples, parser-derived flags, then related commands.

    argparse also uses the formatter for error-only usage. That path remains a
    usage line, and never echoes argument values or dispatches a handler.
    """

    def __init__(self, prog, *, command=None, root_prog=None, common=None, **kwargs):
        super().__init__(prog, **kwargs)
        self.command, self.root_prog, self.common = command, root_prog or prog, common
        self._usage_text = ''
        self._actions = []
        self._sections = False
        self._texts = []

    def add_usage(self, usage, actions, groups, prefix=None):
        if self.command is not None and usage is not None:
            usage = self._with_unnamed_options(usage, actions)
        self._usage_text = self._format_usage(usage, actions, groups, 'USAGE: ')

    def _with_unnamed_options(self, usage, actions):
        """A command row's usage plus ``[--opt METAVAR]`` for each option the parser has that the row does not
        name, such as one a caller adds after mount (A-T9 CSO N3); every usage line gets them."""
        extra = []
        for action in actions:
            if (not action.option_strings or action.help == argparse.SUPPRESS
                    or isinstance(action, argparse._HelpAction)):
                continue
            if any(re.search(r'(?<![\w-])' + re.escape(o) + r'(?![\w-])', usage) for o in action.option_strings):
                continue
            part = action.option_strings[0]
            if action.nargs != 0:
                part += ' ' + self._format_args(action, self._get_default_metavar_for_optional(action))
            extra.append('[' + part.replace('%', '%%') + ']')
        if not extra:
            return usage
        return '\n'.join(line + ' ' + ' '.join(extra) for line in usage.split('\n'))

    def add_text(self, text):
        if text and text != argparse.SUPPRESS:
            self._texts.append(text)

    def start_section(self, heading):
        self._sections = True
        super().start_section(heading)

    def add_argument(self, action):
        if action.help != argparse.SUPPRESS:
            self._actions.append(action)
        super().add_argument(action)

    def _flags(self, actions):
        self._indent()
        try:
            return ''.join(self._format_action(a) for a in actions).rstrip()
        finally:
            self._dedent()

    def format_help(self):
        if not self._sections:
            return self._usage_text
        if self.command is not None:
            spec = self.command
            examples = '\n'.join('  ' + self.root_prog + ' ' + line for line in spec.examples)
            related = '\n'.join('  ' + self.root_prog + ' ' + line for line in spec.see_also)
            return (spec.purpose + '\n\n' + self._usage_text.rstrip() + '\n\nEXAMPLES\n' + examples
                    + '\n\nFLAGS\n' + self._flags(self._actions) + '\n\nSEE ALSO\n' + related + '\n')
        common = self.common or ()
        common_names = {name for name, _ in common}
        shortcuts = '\n'.join(f'  {name}  {purpose}' for name, purpose in common)
        commands, flags = [], []
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                commands.extend(f'  {choice.dest}  {choice.help}' for choice in action._choices_actions
                                if choice.dest not in common_names)
            else:
                flags.append(action)
        purpose = '\n'.join(self._texts)
        return ((purpose + '\n\n' if purpose else '') + self._usage_text.rstrip()
                + ('\n\nCOMMON COMMANDS\n' + shortcuts if shortcuts else '')  # apu only (PRD §3)
                + '\n\nCOMMANDS\n' + '\n'.join(commands)
                + '\n\nFLAGS\n' + self._flags(flags) + '\n')


def configure_root(parser, aliases):
    """APU may call this after mounting its own commands, retaining its description."""
    common = tuple((name, aliases[name].purpose) for name in ('add', 'watch', 'result', 'export') if name in aliases)
    parser.formatter_class = partial(Formatter, common=common)


def configure_command(parser, command, prog):
    parser.formatter_class = partial(Formatter, command=command, root_prog=prog)


def exit_codes(prog):
    return ('Exit codes\n\n' + '\n'.join(f'{code}  {text}' for code, text in sorted(EXIT_CODES.items()))
            + f'\n{INTERRUPTED}  interrupted (signal convention)\n')


def registry(extra=None):
    result = dict(extra or {})
    if 'exit-codes' in result:
        raise ValueError('exit-codes is generated from the shared output contract')
    if any(not isinstance(name, str) or not callable(render) for name, render in result.items()):
        raise ValueError('topics must map static names to render functions')
    result['exit-codes'] = exit_codes
    return result


def topic_args(parser):
    parser.add_argument('topic', nargs='?', metavar='TOPIC', help='topic name; omit to list topics')


def topic(args):
    topics = args._help_topics
    if args.topic is None:
        print('Help topics:\n' + '\n'.join('  ' + name for name in sorted(topics)))
        print(f'\nUse {args._prog} help TOPIC to read a topic.')
        return 0
    render = topics.get(args.topic)
    if render is None:
        raise CliError(USAGE, 'unknown help topic', 'no static topic by that name', ('help',))
    try:
        text = render(args._prog)
        if not isinstance(text, str):
            raise TypeError
    except Exception:
        # The renderer belongs to the mounting application (APU's agent-yaml). Its failure is a fixed refusal: the
        # exception text is never printed, as it could carry caller values (task-63894f4a). KeyboardInterrupt is not
        # an Exception, so Ctrl-C stays exit 130 in tree.dispatch.
        # A CliError raised by the renderer is flattened to this fixed text on purpose: its message is the
        # application's, not the CLI's, so it is treated like any other renderer failure.
        raise CliError(NO, 'the help topic cannot be shown', 'its renderer failed', ('help',)) from None
    print(text, end='' if text.endswith('\n') else '\n')
    return 0
