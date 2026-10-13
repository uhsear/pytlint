#!/usr/bin/env python
"""Lint an ArcGIS Python toolbox (.pyt) by parsing it, never by importing it.

A .pyt is a Python file, so every failure in it is a runtime failure, and Pro
reports almost none of them. The two that cost the most time:

    def getParameterInfo(self):
        return [p0, p1, p2, p3]          # four parameters
    def updateMessages(self, parameters):
        if parameters[4].value:          # IndexError, swallowed by Pro
            ...

The dialog greys out or refuses to open, with no traceback and no message. The
second flavour fails without saying why: execute wraps the work in a bare except,
calls arcpy.AddError(...) with a fixed message and returns, so the exception
that caused the failure is gone.

pylint and flake8 are better Python linters than this will ever be, and you
should run them too. They do not know what a .pyt is. They cannot tell you that
parameters[4] is past the end, because the length is decided by a different
method in the same class, and they have no reason to care that a bare return
after AddError is the difference between a failed nightly job and a silent one.
The ArcGIS-specific alternative is to open the toolbox in Pro and click every
tool, which needs Pro, a licence, and a person.

This reads the file with the ast module. It never imports the toolbox, so no
module-level code runs, no arcpy is needed, and it works in CI on a machine
with no Esri software on it.

    python pytlint.py --self-test
    python pytlint.py MyTools.pyt
    python pytlint.py toolboxes/*.pyt --json
    python pytlint.py MyTools.pyt --select PYT001,PYT006
    python pytlint.py --script nightly_job.py

--script widens the subject from a .pyt to a plain .py entry point, because the
disaster above is not about the extension. A scheduled script whose main()
catches Exception, writes the traceback to a log and returns exits 0 too, and
Task Scheduler has reported it healthy every night since it broke. That mode
drops every Toolbox rule and keeps the four that apply to a script.

Exit codes: 0 clean, 1 an error-severity finding, 2 a file could not be read or
argparse refused the command line, 64 no path or an unknown rule code.
"""

from __future__ import print_function

import argparse
import ast
import contextlib
import io
import json
import os
import sys
import tempfile
import warnings

from pathlib import Path

# =============================================================================
# CONFIGURATION. Deliberately not flags. Change here, not at the call site.
# =============================================================================

# Methods arcpy calls on every tool class. A tool without these three never runs.
REQUIRED_TOOL_METHODS = ("__init__", "getParameterInfo", "execute")

# Signatures arcpy calls positionally. The arity is what breaks. The names are
# checked too, because a wrong name here is always a copy-paste from a different
# hook, and the next person to read the file needs them to match the documentation.
EXPECTED_SIGNATURES = {
    "execute": ("self", "parameters", "messages"),
    "updateParameters": ("self", "parameters"),
    "updateMessages": ("self", "parameters"),
}

# The only values arcpy.Parameter documents for these two keywords.
VALID_PARAMETER_TYPES = ("Required", "Optional", "Derived")
VALID_DIRECTIONS = ("Input", "Output")

# Methods that receive the parameter list and can therefore index past its end.
PARAMETER_LIST_METHODS = ("updateParameters", "updateMessages", "execute")

# =============================================================================
# End of CONFIGURATION.
# =============================================================================

# Code, severity, one line of description. Severity decides the exit code, so a
# rule is an error only when the finding is certain breakage, not a smell.
RULES = (
    ("PYT000", "error", "the file does not parse as Python"),
    ("PYT001", "error", "a parameter index is past the end of getParameterInfo"),
    ("PYT002", "error", "two parameters in one tool share a name"),
    ("PYT003", "warning", "a Required parameter is declared after an Optional one"),
    ("PYT004", "warning", "updateMessages assigns .value, which Pro discards"),
    ("PYT005", "warning", "an Output parameter is never written in execute"),
    ("PYT006", "error", "AddError is followed by a bare return instead of a raise"),
    ("PYT007", "warning", "a tool class has no isLicensed"),
    ("PYT008", "error", "self.tools names a class that is not defined in this file"),
    ("PYT009", "error", "a tool class is missing a method arcpy calls"),
    ("PYT010", "warning", "a class has no self.label or no self.description"),
    ("PYT011", "error", "execute has the wrong signature"),
    ("PYT012", "error", "the file defines no Toolbox class"),
    ("PYT013", "error", "the Toolbox class never assigns self.tools"),
    ("PYT014", "error", "getParameterInfo returns nothing"),
    ("PYT015", "error", "a parameterType or direction value is not a documented one"),
    ("PYT016", "error", "updateParameters or updateMessages has the wrong signature"),
    ("PYT017", "warning", "self.canRunInBackground is set, and Pro ignores it"),
    ("PYT018", "warning", "the Toolbox class has no self.alias"),
    ("PYT019", "error", "self.tools is built dynamically, so the toolbox opens empty"),
    ("PYT020", "error", "execute catches everything and reports no traceback"),
    ("PYT021", "warning", "sys.path is given one absolute path instead of a fallback"),
    ("PYT022", "error", "a string escape ate the backslash out of a path literal"),
    ("PYT023", "error", "a script entry point catches everything and still exits 0"),
    ("PYT024", "warning", "a parser defines --apply without allow_abbrev=False "
                          "(optional, reported only under --select)"),
)

# The codes that mean anything in a plain .py under --script. Everything else
# in RULES is about a Toolbox class, so on a script every one of them is a
# false positive -- PYT012 alone is why "pytlint some_script.py" was useless.
# This is a keep list rather than a drop list on purpose: a rule added later
# is about a toolbox until somebody decides otherwise, and stays out of here.
# The finding for a file that could not be parsed. No filter may remove it.
UNPARSED = "PYT000"

SCRIPT_CODES = ("PYT000", "PYT021", "PYT022", "PYT023", "PYT024")

# Rules that are off unless --select names them. PYT024 is a house convention
# for tools that write, not a defect every toolbox has, so turning it on by
# default would add a finding to working files that never asked for it.
OPTIONAL_CODES = ("PYT024",)

RULE_SEVERITY = dict((code, severity) for code, severity, _ in RULES)
ALL_CODES = tuple(code for code, _, _ in RULES)


class Finding(object):
    """One diagnostic, with everything needed to print it as a compiler line."""

    def __init__(self, code, line, message):
        self.code = code
        self.severity = RULE_SEVERITY[code]
        self.line = line
        self.message = message

    @property
    def sort_key(self):
        return (self.line, self.code)

    def as_dict(self, path=None):
        out = {"line": self.line, "code": self.code,
               "severity": self.severity, "message": self.message}
        if path is not None:
            out["path"] = str(path)
        return out

    def __repr__(self):
        return "Finding(%s, line=%d, %r)" % (self.code, self.line, self.message)


# --------------------------------------------------------------- ast helpers

def _dotted(node):
    """Dotted name for a Name or Attribute chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _const_index(subscript):
    """Non-negative literal int index of a Subscript, else None.

    Negative indices are skipped on purpose. parameters[-1] is in range for
    every non-empty list, so reporting it would be noise.
    """
    sliced = subscript.slice
    # Python 3.8 wraps a simple subscript in ast.Index. 3.9 and later do not.
    if sliced.__class__.__name__ == "Index":
        sliced = sliced.value
    if isinstance(sliced, ast.Constant) and isinstance(sliced.value, int) \
            and not isinstance(sliced.value, bool) and sliced.value >= 0:
        return sliced.value
    return None


def _string(node):
    """The value of a string literal node, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _keyword(call, name):
    """String value of a keyword argument on a call, else None."""
    for kw in call.keywords:
        if kw.arg == name:
            return _string(kw.value)
    return None


def _methods(cls):
    """Method name to FunctionDef. A redefinition wins, as Python decides it."""
    found = {}
    for stmt in cls.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[stmt.name] = stmt
    return found


def _self_assignments(cls):
    """Every 'self.x = ...' anywhere in the class, as name to its first Assign."""
    found = {}
    for node in ast.walk(cls):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Attribute) and \
                    isinstance(target.value, ast.Name) and \
                    target.value.id == "self" and target.attr not in found:
                found[target.attr] = node
    return found


def _nested_class_names(tree):
    """Every class name defined somewhere other than the module level.

    arcpy enumerates only static, module-level tool classes, so a class defined
    inside a function or inside another class is not a tool however it is
    listed in self.tools.
    """
    top = set(stmt.name for stmt in tree.body if isinstance(stmt, ast.ClassDef))
    return set(node.name for node in ast.walk(tree)
               if isinstance(node, ast.ClassDef)) - top


def _absolute_literal(node):
    r"""The text of a string literal holding an absolute path, else None.

    os.path.isabs is not usable here. It answers for the platform the linter is
    running on, and a .pyt written on Windows is linted in CI on Linux, where
    r"C:\GIS\shared" is a relative path and the finding would disappear.
    """
    text = _string(node)
    if not text:
        return None
    if text.startswith("/") or text.startswith("\\"):
        return text
    if len(text) > 2 and text[0].isalpha() and text[1] == ":" \
            and text[2] in "/\\":
        return text
    return None


def _mangled_path(text):
    """The control character a string escape left in a path literal, else None.

    Read from the value ast already decoded, never from the source text. That
    is the whole trick: "C:\0987.gdb" is C:, a NUL byte, then 987.gdb,
    because \0 is a valid octal escape and Python ate the separator. Letting
    the parser do the decoding also settles the case that catches every
    hand-written scanner -- \0, \07 and \007 are one escape each, not two.

    Path-shaped means a drive letter followed by a separator or by the
    control character that ate it, a leading backslash, or a surviving
    backslash in a string with no space in it. A bare backslash was tried and
    dropped: it fired on a multi-line docstring that quotes a UNC example. So
    did an extension list, on a docstring that mentions a .gdb and holds a
    newline.
    """
    drive = (len(text) > 2 and text[0].isalpha() and text[1] == ":"
             and (text[2] in "/\\" or ord(text[2]) < 32))
    if not (drive or text.startswith("\\") or
            ("\\" in text and " " not in text)):
        return None
    for char in text:
        if ord(char) < 32:
            return char
    return None


# Names that end the process with a status the caller can see. sys.exit(0) is
# absent on purpose: it exits, but it exits clean, so it is the same lie as
# falling off the end of the handler.
EXIT_CALLS = ("sys.exit", "exit", "os._exit", "os.abort")


def _exits_nonzero(node):
    """True when this subtree can end the process with a non-zero status."""
    for child in ast.walk(node):
        if isinstance(child, ast.Raise):
            return True
        if not isinstance(child, ast.Call):
            continue
        if _dotted(child.func) not in EXIT_CALLS:
            continue
        status = child.args[0] if child.args else None
        if isinstance(status, ast.Constant) and status.value in (0, None):
            continue
        return True
    return False


def _main_guard(tree):
    """The line of a module-level `if __name__ == "__main__":`, else None."""
    for stmt in tree.body:
        if not isinstance(stmt, ast.If):
            continue
        for child in ast.walk(stmt.test):
            if isinstance(child, ast.Name) and child.id == "__name__":
                return stmt.lineno
    return None


def _catches_everything(handler):
    """True for a bare except, and for one naming Exception or BaseException.

    A narrow except is deliberate control flow. Only the broad one hides a
    failure nobody chose to hide.
    """
    if handler.type is None:
        return True
    parts = handler.type.elts if isinstance(handler.type, ast.Tuple) \
        else [handler.type]
    return any(_dotted(part) in ("Exception", "BaseException")
               for part in parts)


# Names that put a traceback where a person can read it. logging.exception and
# traceback.print_exc do it as surely as traceback.format_exc does.
TRACEBACK_CALLS = ("format_exc", "print_exc", "format_exception", "exception")


def _reports_failure(handler):
    """True when the handler re-raises, or puts the traceback somewhere.

    A bare Name counts only when it is called. "except Exception as exception"
    binds that name, and formatting the bound exception into a message does not
    report the traceback.
    """
    called = set(node.func for node in ast.walk(handler)
                 if isinstance(node, ast.Call))
    for node in ast.walk(handler):
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, ast.Name) and node.id in TRACEBACK_CALLS and (
                node.id != "exception" or node in called):
            return True
        if isinstance(node, ast.Attribute) and node.attr in TRACEBACK_CALLS:
            return True
    return False


def _arg_names(fn):
    """The arguments arcpy fills positionally.

    posonlyargs is in here because a "def execute(self, parameters, messages, /)"
    is called exactly the way arcpy calls it. Reading args.args alone left that
    list empty and reported a working signature as the wrong one.
    """
    return tuple(arg.arg for arg in fn.args.posonlyargs + fn.args.args)


def _signature_text(fn):
    """The argument list as it is written, for the message only.

    _arg_names deliberately sees only the positional arguments, because those
    are the ones arcpy fills, and the comparison has to stay that way. Building
    the message from the same list printed "execute(self)" for a
    "def execute(self, *args)", which sends the reader to a line that does not
    say what the finding says it says.
    """
    args = fn.args
    parts = [arg.arg for arg in args.posonlyargs]
    if parts:
        parts.append("/")
    parts.extend(arg.arg for arg in args.args)
    if args.vararg is not None:
        parts.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        parts.append("*")
    parts.extend(arg.arg for arg in args.kwonlyargs)
    if args.kwarg is not None:
        parts.append("**" + args.kwarg.arg)
    return ", ".join(parts)


def _param_arg(fn, position=1):
    """The name this method gave its parameter list, else None.

    Read from the signature instead of assumed to be "parameters", because a
    tool that called it "params" still has to be checked for an index overrun.
    """
    names = _arg_names(fn)
    if len(names) > position:
        return names[position]
    return None


def _subscripts_of(fn, name):
    """(index, node) for every name[<literal int>] inside fn."""
    out = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) \
                and node.value.id == name:
            index = _const_index(node)
            if index is not None:
                out.append((index, node))
    return out


def _statement_blocks(fn):
    """Every statement list inside fn, so the order within a block stays readable."""
    for node in ast.walk(fn):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                yield block


def _is_add_error(stmt):
    """An arcpy.AddError(...) or messages.addErrorMessage(...) statement."""
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return False
    name = _dotted(stmt.value.func)
    if not name:
        return False
    return name.split(".")[-1] in ("AddError", "AddErrorMessage", "addErrorMessage")


def _is_bare_return(stmt):
    """return, or return None. Either one hands Pro a success."""
    if not isinstance(stmt, ast.Return):
        return False
    return stmt.value is None or (isinstance(stmt.value, ast.Constant)
                                  and stmt.value.value is None)


# The flag that makes a tool write. Exact spelling only: --apply-all is a
# different option, and a prefix of it is a different question.
WRITE_FLAG = "--apply"

# Calls that return an option group. An option added to a group belongs to
# the parser the group came from, and so does that parser's allow_abbrev.
GROUP_METHODS = ("add_argument_group", "add_mutually_exclusive_group")


def _abbrev_guard(call):
    """True, False, or None when the allow_abbrev value is not decidable.

    None covers allow_abbrev=SOME_NAME and a **kwargs splat. Reporting either
    one would be a guess, and this rule only reports what the source says.
    """
    for kw in call.keywords:
        if kw.arg == "allow_abbrev":
            if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, bool):
                return not kw.value.value
            return None
        if kw.arg is None:
            return None
    return False


def _mentions_abbrev(fn):
    """True when the function body names allow_abbrev in any way.

    A keyword, an attribute, or a string key such as kw["allow_abbrev"] = False
    all count. The body is read, not run, so any mention makes the verdict
    undecidable and the call site is not reported.
    """
    for node in ast.walk(fn):
        if isinstance(node, ast.keyword) and node.arg == "allow_abbrev":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "allow_abbrev":
            return True
        if isinstance(node, ast.Constant) and node.value == "allow_abbrev":
            return True
    return False


def _parser_classes(tree):
    """ArgumentParser subclasses in the file, mapped to "may set its own guard".

    A tool that subclasses ArgumentParser only to override error() builds its
    parser as _Parser(...), and a rule that knew only the name ArgumentParser
    passed that parser while argparse read --ap as --apply. A subclass whose
    own __init__ names allow_abbrev may set the guard there, so its guard is
    not decidable from the call site. An __init__ that never names it cannot
    set it, so the call site decides, exactly as for a subclass with none.
    """
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    found = {}
    grew = True
    # Repeat until nothing new is found, so a subclass of a subclass is caught
    # whichever order the two are written in.
    while grew:
        grew = False
        for cls in classes:
            if cls.name in found:
                continue
            for base in cls.bases:
                name = _dotted(base)
                last = name.split(".")[-1] if name else None
                if last == "ArgumentParser" or last in found:
                    init = _methods(cls).get("__init__")
                    found[cls.name] = (init is not None and
                                       _mentions_abbrev(init)) or \
                        found.get(last, False)
                    grew = True
                    break
    return found


def _unguarded_write_parsers(tree):
    """(parser line, factory, --apply line) for each parser a prefix can reach.

    A subparser from add_parser() is its own ArgumentParser with its own
    allow_abbrev, so a guarded parent does not protect it. An argument group
    is not a parser, so its options follow the parser that made it.

    shortcut: names are tracked in source order across the whole file, not per
    scope. Two functions that each bind "ap" are read correctly, because each
    binding comes before its own add_argument calls. A parser handed to a
    helper as an argument is not followed, and is not reported.
    """
    nodes = [node for node in ast.walk(tree)
             if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Call))]
    # An Assign sorts before the Call on its own right-hand side, because the
    # target starts further left on the same line.
    nodes.sort(key=lambda node: (node.lineno, node.col_offset))
    subclasses = _parser_classes(tree)
    bound = {}
    records = []
    for node in nodes:
        if not isinstance(node, ast.Call):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [_dotted(target) for target in targets]
            value = node.value
            factory = _dotted(value.func) if isinstance(value, ast.Call) else None
            last = factory.split(".")[-1] if factory else None
            record = None
            if last in ("ArgumentParser", "add_parser") or last in subclasses:
                guard = _abbrev_guard(value)
                if guard is False and subclasses.get(last):
                    guard = None
                record = {"line": value.lineno, "factory": last,
                          "guard": guard, "apply": None}
                records.append(record)
            elif last in GROUP_METHODS and isinstance(value.func, ast.Attribute):
                record = bound.get(_dotted(value.func.value))
            for name in names:
                if name is None:
                    continue
                if record is None:
                    bound.pop(name, None)
                else:
                    bound[name] = record
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "add_argument":
            continue
        record = bound.get(_dotted(func.value))
        if record is not None and record["apply"] is None and any(
                _string(arg) == WRITE_FLAG for arg in node.args):
            record["apply"] = node.lineno
    return [(r["line"], r["factory"], r["apply"]) for r in records
            if r["apply"] is not None and r["guard"] is False]


# ----------------------------------------------------------------- parameters

class ParamInfo(object):
    """One arcpy.Parameter(...) construction found in getParameterInfo."""

    def __init__(self, line, name, ptype, direction):
        self.line = line
        self.name = name
        self.ptype = ptype
        self.direction = direction

    def __repr__(self):
        return "ParamInfo(line=%d, name=%r, %s/%s)" % (
            self.line, self.name, self.ptype, self.direction)


def _is_parameter_call(node):
    """arcpy.Parameter(...), or a bare Parameter(...) from a direct import."""
    if not isinstance(node, ast.Call):
        return False
    name = _dotted(node.func)
    return bool(name) and name.split(".")[-1] == "Parameter"


def _mutated_names(fn):
    """Names grown by append, extend, insert or +=, anywhere inside fn.

    A list filled by params.append(...) in a loop has a length no parser can
    know, so the name is not a trustworthy parameter count even when it was
    first assigned a literal list.
    """
    out = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("append", "extend", "insert") \
                and isinstance(node.func.value, ast.Name):
            out.add(node.func.value.id)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            out.add(node.target.id)
    return out


def _literal_lengths(fn):
    """Name to every literal list or tuple length assigned to it inside fn."""
    out = {}
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign) or \
                not isinstance(node.value, (ast.List, ast.Tuple)):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                out.setdefault(target.id, []).append(len(node.value.elts))
    return out


def _returned_count(fn):
    """How many parameters getParameterInfo really hands arcpy, or None.

    None means the length is not decidable from the source: a list built in a
    loop, a helper call, a name that never held a literal list. Every index
    rule is skipped there on purpose.

    Counting the arcpy.Parameter(...) calls instead is the tempting fallback and
    it is wrong. One Parameter built inside a for loop is one call and five
    parameters, so that fallback reported parameters[4] as past the end of a
    tool that works. An error-severity false report on correct code costs more
    than the miss, because it is the report that makes people stop running the
    linter at all.
    """
    mutated = _mutated_names(fn)
    lengths = _literal_lengths(fn)
    counts = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Return) or node.value is None:
            continue
        value = node.value
        if isinstance(value, (ast.List, ast.Tuple)):
            counts.append(len(value.elts))
        elif isinstance(value, ast.Name) and value.id in lengths \
                and value.id not in mutated:
            # The Esri template shape: params = [param0, param1]; return params.
            counts.append(max(lengths[value.id]))
        else:
            return None
    if not counts:
        return None
    # Two returns of different lengths. Take the longest, so an index that is
    # valid on one branch is never reported as past the end.
    return max(counts)


def _collect_parameters(fn):
    """The parameters in source order, and the count the tool really gets.

    The count comes from what getParameterInfo returns, because that is what
    arcpy receives. A Parameter that is built and never returned is a real
    pattern in a half-finished toolbox, and counting it would inflate the length
    and hide the index overrun this tool exists to find.
    """
    params = []
    by_call = {}
    for node in ast.walk(fn):
        if _is_parameter_call(node):
            by_call[node] = ParamInfo(node.lineno,
                                      _keyword(node, "name"),
                                      _keyword(node, "parameterType"),
                                      _keyword(node, "direction"))
            params.append(by_call[node])
    params.sort(key=lambda p: p.line)
    ordered = _returned_order(fn, by_call)
    if ordered is not None:
        params = ordered + [p for p in params if p not in ordered]
    return params, _returned_count(fn)


def _returned_order(fn, by_call):
    """The ParamInfo list in the order getParameterInfo returns it, else None.

    The dialog shows, and arcpy indexes, the returned order, not the order the
    Parameter objects were built in. Only a single return of a literal list or
    tuple is read, and only when every element is a name bound once to a
    Parameter call or a Parameter call itself. Anything else keeps source
    order, which is right whenever the two orders agree.
    """
    bound = {}
    lists = {}
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if node.value in by_call:
                bound.setdefault(target.id, []).append(by_call[node.value])
            elif isinstance(node.value, (ast.List, ast.Tuple)):
                lists.setdefault(target.id, []).append(node.value)
    returns = [node.value for node in ast.walk(fn)
               if isinstance(node, ast.Return) and node.value is not None]
    if len(returns) != 1:
        return None
    value = returns[0]
    if isinstance(value, ast.Name):
        if len(lists.get(value.id, ())) != 1 or value.id in _mutated_names(fn):
            return None
        value = lists[value.id][0]
    if not isinstance(value, (ast.List, ast.Tuple)):
        return None
    ordered = []
    for element in value.elts:
        if isinstance(element, ast.Name) and len(bound.get(element.id, ())) == 1:
            ordered.append(bound[element.id][0])
        elif element in by_call:
            ordered.append(by_call[element])
        else:
            return None
    if len(set(map(id, ordered))) != len(ordered):
        return None
    return ordered


def _written_indexes(fn, pname):
    """Indexes execute writes, either as an attribute or through SetParameter."""
    written = set()
    if pname is None:
        return written
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and \
                        isinstance(target.value, ast.Subscript) and \
                        isinstance(target.value.value, ast.Name) and \
                        target.value.value.id == pname:
                    index = _const_index(target.value)
                    if index is not None:
                        written.add(index)
        elif isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name and name.split(".")[-1] in ("SetParameter", "SetParameterAsText") \
                    and node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, int):
                written.add(node.args[0].value)
    return written


# ------------------------------------------------------------------ pure core

def _check_signatures(methods, out):
    """Arity and argument names against what arcpy calls positionally."""
    for name, expected in EXPECTED_SIGNATURES.items():
        fn = methods.get(name)
        if fn is None:
            continue
        actual = _arg_names(fn)
        if actual == expected:
            continue
        code = "PYT011" if name == "execute" else "PYT016"
        out.append(Finding(code, fn.lineno,
                           "%s(%s) does not match %s(%s), which is the "
                           "signature arcpy calls"
                           % (name, _signature_text(fn), name,
                              ", ".join(expected))))


def _check_parameters(cls_name, params, out):
    """Everything decided by the Parameter constructions on their own."""
    seen = {}
    for param in params:
        if param.name is None:
            continue
        if param.name in seen:
            out.append(Finding("PYT002", param.line,
                               "%s declares the parameter name %r twice, first "
                               "at line %d. Every lookup by that name reaches "
                               "one of them and the other is unreachable."
                               % (cls_name, param.name, seen[param.name])))
        else:
            seen[param.name] = param.line

    optional_at = None
    for param in params:
        if param.ptype == "Optional" and optional_at is None:
            optional_at = param.line
        elif param.ptype == "Required" and optional_at is not None:
            out.append(Finding("PYT003", param.line,
                               "Required parameter %r follows the Optional one "
                               "at line %d. The dialog lists optional parameters "
                               "last, so the order the user sees is not this one."
                               % (param.name, optional_at)))

    for param in params:
        if param.ptype is not None and param.ptype not in VALID_PARAMETER_TYPES:
            out.append(Finding("PYT015", param.line,
                               "parameterType=%r is not one of %s"
                               % (param.ptype, ", ".join(VALID_PARAMETER_TYPES))))
        if param.direction is not None and param.direction not in VALID_DIRECTIONS:
            out.append(Finding("PYT015", param.line,
                               "direction=%r is not one of %s"
                               % (param.direction, ", ".join(VALID_DIRECTIONS))))


def _check_tool_class(cls, out, is_toolbox=False):
    """Every rule that applies to one class. Appends to out, returns nothing."""
    methods = _methods(cls)
    assigns = _self_assignments(cls)

    # One message for both attributes claimed both consequences whichever one
    # was missing, so a tool with a label was told its dialog shows the class
    # name. The consequence has to match the attribute that is actually absent.
    for attr, consequence in (("label", "the dialog shows the class name"),
                              ("description", "the help pane is empty")):
        if attr not in assigns:
            out.append(Finding("PYT010", cls.lineno,
                               "%s never assigns self.%s, so %s"
                               % (cls.name, attr, consequence)))

    if "canRunInBackground" in assigns:
        out.append(Finding("PYT017", assigns["canRunInBackground"].lineno,
                           "self.canRunInBackground is an ArcMap setting. Pro "
                           "ignores it, so this line promises something it does "
                           "not do."))

    if is_toolbox:
        if "alias" not in assigns:
            out.append(Finding("PYT018", cls.lineno,
                               "Toolbox never assigns self.alias, so the "
                               "toolbox cannot be called from arcpy by name"))
        return

    for name in REQUIRED_TOOL_METHODS:
        if name not in methods:
            out.append(Finding("PYT009", cls.lineno,
                               "%s has no %s. arcpy calls it on every tool."
                               % (cls.name, name)))

    if "isLicensed" not in methods:
        out.append(Finding("PYT007", cls.lineno,
                           "%s has no isLicensed. The tool then stays enabled "
                           "whatever extension it needs, and fails at run time "
                           "instead of greying out." % cls.name))

    _check_signatures(methods, out)

    # None means the count is not decidable from the source. Every index rule
    # below stays quiet then, rather than guessing at a length.
    params, count = [], None
    get_info = methods.get("getParameterInfo")
    if get_info is not None:
        params, count = _collect_parameters(get_info)
        returns_value = any(isinstance(node, ast.Return) and node.value is not None
                            for node in ast.walk(get_info))
        if not returns_value:
            out.append(Finding("PYT014", get_info.lineno,
                               "%s.getParameterInfo returns nothing, so arcpy "
                               "receives None where it expects a list of "
                               "parameters" % cls.name))
        _check_parameters(cls.name, params, out)

    # ---- the index overrun, the headline rule
    if count is not None:
        for method_name in PARAMETER_LIST_METHODS:
            fn = methods.get(method_name)
            if fn is None:
                continue
            pname = _param_arg(fn)
            if pname is None:
                continue
            for index, node in _subscripts_of(fn, pname):
                if index >= count:
                    out.append(Finding(
                        "PYT001", node.lineno,
                        "%s.%s reads %s[%d] but getParameterInfo returns %d "
                        "parameter(s), so the highest valid index is %d. Pro "
                        "swallows the IndexError and the dialog will not open."
                        % (cls.name, method_name, pname, index, count,
                           count - 1)))

    # ---- a value written where Pro has already read it
    update_messages = methods.get("updateMessages")
    if update_messages is not None:
        pname = _param_arg(update_messages)
        for node in ast.walk(update_messages):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Attribute) and \
                        target.attr in ("value", "values") and \
                        isinstance(target.value, ast.Subscript) and \
                        isinstance(target.value.value, ast.Name) and \
                        target.value.value.id == pname:
                    out.append(Finding("PYT004", node.lineno,
                                       "updateMessages assigns .%s. Pro has "
                                       "already read the values by this point "
                                       "and discards the change. Set a value in "
                                       "updateParameters instead." % target.attr))

    execute = methods.get("execute")
    if execute is None:
        return

    # ---- an Output parameter execute forgets to fill in
    # Skipped with an undecidable count, because the position a parameter holds
    # in the returned list is the index execute writes, and that is unknown.
    written = _written_indexes(execute, _param_arg(execute))
    for index, param in enumerate(params):
        if count is None or index >= count:
            break
        if param.direction == "Output" and index not in written:
            out.append(Finding("PYT005", param.line,
                               "parameter %r is direction=Output but execute "
                               "never assigns %s[%d]. Anything downstream in a "
                               "model receives an empty result."
                               % (param.name,
                                  _param_arg(execute) or "parameters", index)))

    # ---- AddError then return, the failure that reports success
    for block in _statement_blocks(execute):
        error_line = None
        for stmt in block:
            if _is_add_error(stmt):
                error_line = stmt.lineno
            elif isinstance(stmt, ast.Raise):
                error_line = None
            elif error_line is not None and _is_bare_return(stmt):
                out.append(Finding(
                    "PYT006", stmt.lineno,
                    "execute reports an error at line %d and then returns "
                    "instead of raising. Raise arcpy.ExecuteError, so the stop "
                    "is in the code and does not depend on how the caller "
                    "reads the error message." % error_line))
                error_line = None

    # ---- a broad except that leaves nothing to debug
    # A tool that catches Exception and then neither re-raises nor prints the
    # traceback gives Pro either a bare "Serious Application Error" or a
    # successful run, and the person holding the failure has no line number to
    # send anybody. Delegating to a shared wrapper is silent here on purpose:
    # the handler is then in the wrapper, and this rule reads the handler.
    for node in ast.walk(execute):
        if not isinstance(node, ast.Try):
            continue
        for handler in node.handlers:
            if not _catches_everything(handler) or _reports_failure(handler):
                continue
            out.append(Finding(
                "PYT020", handler.lineno,
                "execute catches every exception here and then neither "
                "re-raises nor reports the traceback, so the cause of the "
                "failure is lost. Call traceback.format_exc() into the "
                "message and raise arcpy.ExecuteError."))


# The shapes that mean a tool list is decided while the toolbox loads. A
# Starred element splats a list built elsewhere and belongs with the rest.
DYNAMIC_TOOLS = (ast.Call, ast.ListComp, ast.GeneratorExp, ast.SetComp,
                 ast.DictComp, ast.Starred)

# The consequence is the same for every shape, and it is the quietest failure
# in this whole file: the toolbox renders with no tools in it and nothing
# anywhere says why. The toolbox this rule was written from carries a warning
# left in it afterwards -- "do NOT reintroduce a dynamic tool factory here" --
# because a factory had already emptied it once and cost a day to explain.
EMPTY_TOOLBOX = ("%s. arcpy enumerates only static, module-level tool classes, "
                 "so Pro opens this toolbox EMPTY, with no error, no message "
                 "and no traceback.")


def check_source(source, script=False):
    """Every finding for one toolbox source, or for one plain .py under script.

    Pure: no file, no arcpy, no network, and the file is never imported, so
    nothing in it executes.

    script widens the subject from a .pyt to a scheduled .py entry point. It
    does not add rules -- PYT022 and PYT023 run either way -- it drops the
    toolbox rules, which every script in the world fails.
    """
    # Windows editors save a .pyt with a UTF-8 byte order mark, and Python
    # strips that mark when it imports the file. ast.parse does not strip it
    # from a string, so leaving it here reports PYT000 on a toolbox that loads.
    if source.startswith("\ufeff"):
        source = source[1:]
    # An invalid escape such as "\g" in the toolbox makes the compiler warn,
    # and the warning lands on stderr as if pytlint had something to say about
    # itself. Under python -W error it would even become a PYT000 that the
    # file does not deserve. The file is being read, not run, so silence it.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        # Python 3.9 to 3.11 raise ValueError, not SyntaxError, for a NUL byte.
        return [Finding("PYT000", getattr(exc, "lineno", None) or 1,
                        getattr(exc, "msg", None) or str(exc))]

    out = []
    classes = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            classes[stmt.name] = stmt
    nested = _nested_class_names(tree)

    # ---- sys.path pinned to one absolute path
    # Anywhere in the file, because this runs at import time and a toolbox is
    # free to do it inside a function.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _dotted(node.func)
        if target not in ("sys.path.insert", "sys.path.append"):
            continue
        argument = node.args[1:2] if target.endswith("insert") else node.args[:1]
        literal = _absolute_literal(argument[0]) if argument else None
        if literal is None:
            continue
        out.append(Finding(
            "PYT021", node.lineno,
            "sys.path is given the one absolute path %s, so the toolbox "
            "imports its package only on a machine where that path exists. "
            "Resolve the folder beside __file__ first and fall back to the "
            "shared copy." % literal))

    # ---- a write flag a typed prefix can reach
    # argparse reads any unique prefix of a long option as that option unless
    # the parser says allow_abbrev=False, so "--ap" on a tool with --apply is
    # the write, typed by somebody who meant to look first.
    for line, factory, apply_line in _unguarded_write_parsers(tree):
        out.append(Finding(
            "PYT024", line,
            "this parser defines %s at line %d and does not pass "
            "allow_abbrev=False to %s(), so argparse reads a unique prefix "
            "such as --ap or --app as %s, and a typed prefix makes the write. "
            "A subparser needs its own allow_abbrev=False; the parent's does "
            "not reach it." % (WRITE_FLAG, apply_line, factory, WRITE_FLAG)))

    # ---- a path literal whose backslash the parser ate
    # Every string in the file, because a path reaches arcpy from a constant,
    # a default argument or a dict just as often as from an assignment.
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        char = _mangled_path(node.value)
        if char is None:
            continue
        out.append(Finding(
            "PYT022", node.lineno,
            "a string escape turned a path separator into chr(%d), so this "
            "literal is not the path it looks like. Write it as a raw string "
            "or double the backslash. ruff, pyflakes and pycodestyle are all "
            "silent here, because the escape is valid." % ord(char)))

    # ---- an entry point that cannot report failure to whatever scheduled it
    # Whole-file on purpose, and deliberately conservative. One raise or one
    # non-zero exit anywhere in the file clears it, because that one can
    # propagate. Checking handlers one at a time reported the inner handler of
    # a retry block -- the outer handler re-raised two lines later, and the
    # process did exit non-zero.
    guard = _main_guard(tree)
    if guard is not None and not _exits_nonzero(tree):
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            if not _catches_everything(node):
                continue
            out.append(Finding(
                "PYT023", node.lineno,
                "this handler catches every exception, and nothing anywhere in "
                "the file raises or exits non-zero, so the process ends 0 "
                "whatever happened. Task Scheduler reports the job healthy "
                "forever. Writing the traceback to a log does not fix it: the "
                "log is not the exit code. Re-raise, or sys.exit(1)."))
            break

    toolbox = classes.get("Toolbox")
    tool_names = []
    if toolbox is None:
        out.append(Finding("PYT012", 1,
                           "no class named Toolbox. Pro looks that name up as a "
                           "string and shows an empty toolbox when it is absent."))
        # Lint every other class anyway, so one missing name does not hide the
        # rest of the file behind a single finding.
        tool_names = [name for name in classes if name != "Toolbox"]
    else:
        _check_tool_class(toolbox, out, is_toolbox=True)
        tools_assign = _self_assignments(toolbox).get("tools")
        if tools_assign is None:
            out.append(Finding("PYT013", toolbox.lineno,
                               "Toolbox never assigns self.tools, so the "
                               "toolbox holds no tools"))
        elif isinstance(tools_assign.value, (ast.List, ast.Tuple)):
            for element in tools_assign.value.elts:
                if isinstance(element, ast.Name):
                    if element.id in nested:
                        out.append(Finding("PYT019", element.lineno, EMPTY_TOOLBOX % (
                            "self.tools names %s, which is defined inside "
                            "another statement instead of at module level"
                            % element.id)))
                        continue
                    # A name listed twice is linted once. Pro loads the class
                    # once, and every finding reported twice is noise.
                    if element.id not in tool_names:
                        tool_names.append(element.id)
                    if element.id not in classes:
                        out.append(Finding(
                            "PYT008", tools_assign.lineno,
                            "self.tools names %s, which is not defined in this "
                            "file. Pro fails to load the whole toolbox, not "
                            "just that one tool." % element.id))
                elif isinstance(element, DYNAMIC_TOOLS):
                    out.append(Finding("PYT019", element.lineno, EMPTY_TOOLBOX %
                                       "self.tools holds an entry built when "
                                       "the toolbox loads rather than a class "
                                       "name"))
        else:
            out.append(Finding("PYT019", tools_assign.lineno, EMPTY_TOOLBOX %
                               "self.tools is built when the toolbox loads "
                               "rather than written as a list of class names"))
            # The tool names are undecidable now, so lint every other class,
            # exactly as the missing-Toolbox branch above does. One finding
            # must not hide the rest of the file behind it.
            tool_names = [name for name in classes if name != "Toolbox"]

    for name in tool_names:
        cls = classes.get(name)
        if cls is not None:
            _check_tool_class(cls, out)

    if script:
        out = [finding for finding in out if finding.code in SCRIPT_CODES]

    out.sort(key=lambda finding: finding.sort_key)
    return out


def filter_findings(findings, select=None, ignore=None):
    """Keep the selected codes, then drop the ignored ones. Ignore wins.

    An optional code is dropped unless select names it, so check_source can
    report everything and the default output still never carries one.

    PYT000 is never dropped. A file that did not parse was not checked, and a
    filtered report of "nothing to report" would pass a build on it.
    """
    kept = [f for f in findings
            if f.code not in OPTIONAL_CODES or f.code in (select or ())]
    if select:
        kept = [f for f in kept if f.code in select or f.code == UNPARSED]
    if ignore:
        kept = [f for f in kept if f.code not in ignore or f.code == UNPARSED]
    return kept


def exit_code(findings, strict=False):
    """1 when something here will actually break, else 0."""
    for finding in findings:
        if finding.severity == "error" or strict:
            return 1
    return 0


def format_finding(finding, path):
    """The compiler-shaped line an editor can jump to."""
    return "%s:%d: %s %s: %s" % (path, finding.line, finding.code,
                                 finding.severity, finding.message)


def parse_codes(text, flag):
    """Split a comma separated code list. An unknown code is a usage error."""
    if not text:
        return set()
    codes = set()
    for piece in text.split(","):
        code = piece.strip().upper()
        if not code:
            continue
        if code not in RULE_SEVERITY:
            raise ValueError("%s: %s is not a rule code. Use --list-rules."
                             % (flag, code))
        codes.add(code)
    return codes


# ------------------------------------------------------------------ self-test

# Every rule gets one embedded .pyt source and its negative twin. The line the
# rule must fire on carries a "#@" marker, so each assertion pins the reported
# line number without anybody counting lines by hand.

HEAD = '''import arcpy


class Toolbox(object):
    def __init__(self):
        self.label = "Demo"
        self.alias = "demo"
        self.description = "Demo toolbox"
        self.tools = [%s]

'''

GOOD_TOOL = '''class Demo(object):
    def __init__(self):
        self.label = "Demo tool"
        self.description = "Does one thing"

    def isLicensed(self):
        return True

    def getParameterInfo(self):
        p0 = arcpy.Parameter(displayName="In", name="in_fc",
                             datatype="GPFeatureLayer",
                             parameterType="Required", direction="Input")
        p1 = arcpy.Parameter(displayName="Out", name="out_fc",
                             datatype="DEFeatureClass",
                             parameterType="Required", direction="Output")
        return [p0, p1]

    def updateParameters(self, parameters):
        if parameters[0].altered:
            parameters[1].value = "out"

    def updateMessages(self, parameters):
        if parameters[1].value:
            parameters[1].clearMessage()

    def execute(self, parameters, messages):
        parameters[1].value = parameters[0].valueAsText
'''



# Not Python at all. A .pyt that a merge tool filled with markup, or a path that
# picked up the wrong file, has to be reported rather than skipped.
XML_FILE = '''<?xml version="1.0" encoding="UTF-8"?>
<metadata>
  <dataIdInfo><idAbs>Parcel centroids</idAbs></dataIdInfo>
</metadata>
'''

# A toolbox that would take the process down with it if anything imported it.
# The %s is a sentinel path: the first line writes it, so the file appearing is
# proof that the module level ran, and the file staying absent is proof it did
# not. The lines after it are what a toolbox does at import time in the field,
# which is why importing one to inspect it is not an option.
LANDMINE = '''import arcpy
import this_module_is_not_installed_anywhere

with open(r"%s", "w") as _handle:
    _handle.write("the module level of the toolbox ran")

raise RuntimeError("a linter that imports a toolbox reaches this line")

CONNECTION = arcpy.ArcSDESQLExecute("sde:not-a-real-server")
_BROKEN = 1 / 0


class Toolbox(object):
    def __init__(self):
        self.label = "Landmine"
        self.alias = "landmine"
        self.description = "Never import me"
        self.tools = [Landmine]


class Landmine(object):
    def __init__(self):
        self.label = "Landmine"
        self.description = "Nothing in here runs"

    def isLicensed(self):
        return True

    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="in_fc", parameterType="Required",
                             direction="Input")
        return [p0]

    def updateMessages(self, parameters):
        if parameters[2].value:
            parameters[2].setErrorMessage("past the end")

    def execute(self, parameters, messages):
        arcpy.AddMessage(parameters[0].valueAsText)
'''


def _pyt(body, tools="Demo"):
    """Wrap a tool class in a valid Toolbox, so only the rule under test fires."""
    return HEAD % tools + body


def _marked(source):
    for number, line in enumerate(source.splitlines(), 1):
        if "#@" in line:
            return number
    raise AssertionError("this test source carries no #@ marker")


def _lines_for(source, code):
    return [f.line for f in check_source(source) if f.code == code]


def _message_for(source, code):
    return [f.message for f in check_source(source) if f.code == code][0]


def _run(argv):
    """main(argv) with its streams captured. Returns (status, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = main(argv)
    return status, out.getvalue(), err.getvalue()


def _fires(source, code):
    """The rule fires exactly once, on the marked line."""
    return _lines_for(source, code) == [_marked(source)]


def _silent(source, code):
    return _lines_for(source, code) == []


CLEAN = _pyt(GOOD_TOOL)


def _harness(stream=None):
    """check(), raises() and finish() over one tally.

    A factory rather than closures inside self_test, so the self-test can run
    a second tally and prove that a failing assertion is counted as one.
    """
    passed = [0]
    failed = []

    def check(cond, label):
        if cond:
            passed[0] += 1
            print("PASS  %s" % label, file=stream)
        else:
            failed.append(label)
            print("FAIL  %s" % label, file=stream)

    def raises(fn, label, kind=ValueError):
        try:
            fn()
        except kind:
            check(True, label)
        except Exception as exc:
            check(False, "%s (wrong exception %r)" % (label, exc))
        else:
            check(False, "%s (no error raised)" % label)

    def finish():
        print("-" * 68, file=stream)
        total = passed[0] + len(failed)
        if failed:
            print("%d assertions, %d failed" % (total, len(failed)), file=stream)
            for item in failed:
                print("  FAILED: %s" % item, file=stream)
            return 1
        print("%d assertions, 0 failed" % total, file=stream)
        return 0

    return check, raises, finish


def self_test():
    """Assertions over the decision core. No arcpy, no toolbox file, no network."""
    check, raises, finish = _harness()

    print("pytlint self-test: no arcpy, no toolbox file, no network")
    print("-" * 68)

    # ---- a toolbox with nothing wrong with it
    check(check_source(CLEAN) == [],
          "a correct toolbox produces no findings at all")

    # ---- the index overrun, the headline rule
    bad_index = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        p1 = arcpy.Parameter(name="b", parameterType="Required", direction="Input")
        return [p0, p1]

    def updateMessages(self, parameters):
        if parameters[4].value:  #@
            pass
''')
    check(_fires(bad_index, "PYT001"),
          "an index past the returned parameter count fires on the reading line")
    check(_silent(bad_index.replace("parameters[4]", "parameters[1]"), "PYT001"),
          "the last valid index is silent")
    check("[4]" in _message_for(bad_index, "PYT001")
          and "returns 2" in _message_for(bad_index, "PYT001"),
          "the message names both the index used and the count returned")
    check("highest valid index is 1" in _message_for(bad_index, "PYT001"),
          "the message names the highest index that would have worked")
    check(_fires(bad_index.replace("parameters[4]", "parameters[2]"), "PYT001"),
          "an index exactly one past the end fires  <-- pinned defect")
    check(_silent(bad_index.replace("parameters[4]", "parameters[-1]"), "PYT001"),
          "a negative index is in range and stays silent")
    check(_silent(bad_index.replace("parameters[4]", "parameters[i]"), "PYT001"),
          "an index computed at run time is not guessed at")

    renamed_list = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        return [p0]

    def updateParameters(self, params):
        params[3].value = 1  #@
''')
    check(_fires(renamed_list, "PYT001"),
          "the parameter list is found under whatever name the method gave it")

    unreturned = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        p1 = arcpy.Parameter(name="b", parameterType="Required", direction="Input")
        return [p0]

    def updateMessages(self, parameters):
        if parameters[1].value:  #@
            pass
''')
    check(_fires(unreturned, "PYT001"),
          "a Parameter built but never returned does not raise the count  <-- pinned defect")

    # ---- the parameter count, and refusing to guess one
    # Every false PYT001 below was produced by the earlier version, which
    # counted arcpy.Parameter(...) calls when the return was not a literal list.
    esri = _pyt('''class Demo(object):
    def getParameterInfo(self):
        param0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        param1 = arcpy.Parameter(name="b", parameterType="Required", direction="Input")
        params = [param0, param1]
        return params

    def updateMessages(self, parameters):
        if parameters[2].value:  #@
            pass
''')
    check(_fires(esri, "PYT001"),
          "the params = [p0, p1] then return params shape is still counted")
    check(_silent(esri.replace("parameters[2]", "parameters[1]"), "PYT001"),
          "the last valid index of that shape is silent")

    loop = _pyt('''class Demo(object):
    def getParameterInfo(self):
        params = []
        for name in ("a", "b", "c", "d", "e"):
            params.append(arcpy.Parameter(name=name, parameterType="Required",
                                          direction="Input"))
        return params

    def updateMessages(self, parameters):
        if parameters[4].value:
            pass
''')
    check(_silent(loop, "PYT001"),
          "a list built by append in a loop is not counted at all  <-- pinned defect")
    check(_silent(loop.replace("parameters[4]", "parameters[40]"), "PYT001"),
          "no index is reported against a loop-built list, however large")

    helper = _pyt('''class Demo(object):
    def getParameterInfo(self):
        return self._build_parameters()

    def updateMessages(self, parameters):
        if parameters[2].value:
            pass
''')
    check(_silent(helper, "PYT001"),
          "parameters built by a helper call are not counted  <-- pinned defect")

    no_info = _pyt('''class Demo(object):  #@
    def execute(self, parameters, messages):
        arcpy.AddMessage(parameters[0].valueAsText)
''')
    check(_silent(no_info, "PYT001"),
          "a class with no getParameterInfo reports no index overrun  <-- pinned defect")
    check("PYT009" in [f.code for f in check_source(no_info)],
          "that class is still reported for the missing method")

    two_returns = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        p1 = arcpy.Parameter(name="b", parameterType="Required", direction="Input")
        if arcpy.CheckExtension("Spatial") == "Available":
            return [p0, p1]
        return [p0]

    def updateMessages(self, parameters):
        if parameters[1].value:
            pass
''')
    check(_silent(two_returns, "PYT001"),
          "an index valid on the longer of two returns is not reported")
    check(_fires(two_returns.replace("parameters[1].value:",
                                     "parameters[2].value:  #@"), "PYT001"),
          "an index past both returns still fires")

    # ---- two parameters with one name
    dupe = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="in_fc", parameterType="Required", direction="Input")
        p1 = arcpy.Parameter(name="in_fc", parameterType="Optional", direction="Input")  #@
        return [p0, p1]
''')
    check(_fires(dupe, "PYT002"),
          "a repeated parameter name fires on the second declaration")
    check(_silent(dupe.replace('name="in_fc", parameterType="Optional"',
                               'name="out_fc", parameterType="Optional"'), "PYT002"),
          "two different parameter names are silent")

    # ---- Required after Optional
    order = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Optional", direction="Input")
        p1 = arcpy.Parameter(name="b", parameterType="Required", direction="Input")  #@
        return [p0, p1]
''')
    check(_fires(order, "PYT003"),
          "a Required parameter after an Optional one fires on the Required one")
    check(_silent(order.replace('name="b", parameterType="Required"',
                                'name="b", parameterType="Optional"'), "PYT003"),
          "Optional after Optional is silent")
    check(_silent(_pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        p1 = arcpy.Parameter(name="b", parameterType="Optional", direction="Input")
        return [p0, p1]
'''), "PYT003"),
          "Required before Optional, the order the dialog uses, is silent")
    # The dialog shows the order getParameterInfo returns, and that order is
    # not always the order the Parameter objects were built in.
    check(_silent(order.replace("return [p0, p1]", "return [p1, p0]"), "PYT003"),
          "Required returned first is silent although the Optional one is "
          "built first  <-- pinned defect")
    swapped = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")  #@
        p1 = arcpy.Parameter(name="b", parameterType="Optional", direction="Input")
        return [p1, p0]
''')
    check(_fires(swapped, "PYT003"),
          "Required returned after Optional fires although it is built first")

    def returned_names(*lines):
        """Parameter names in the order _collect_parameters hands them on."""
        src = "def getParameterInfo(self):\n" + "".join(
            "    " + line + "\n" for line in lines)
        return [p.name for p in _collect_parameters(ast.parse(src).body[0])[0]]

    ma = 'a = arcpy.Parameter(name="a")'
    mb = 'b = arcpy.Parameter(name="b")'
    mc = 'c = arcpy.Parameter(name="c")'
    check(returned_names(ma, mb, "return [b, a]") == ["b", "a"],
          "parameters come in the order the list returns them")
    check(returned_names(ma, mb, "n = 5", "self.x = a", "return (b, a)")
          == ["b", "a"],
          "a returned tuple counts, and assignments to non-parameters are skipped")
    check(returned_names(ma, mb, "params = [b, a]", "return params")
          == ["b", "a"],
          "the Esri template shape params = [...] then return params is read")
    check(returned_names("return [arcpy.Parameter(name='b'), "
                         "arcpy.Parameter(name='a')]") == ["b", "a"],
          "Parameter calls written inside the returned list are read in place")
    check(returned_names(ma, mb, mc, "return [c, a]") == ["c", "a", "b"],
          "a Parameter built and never returned follows the returned ones")
    check(returned_names(ma, mb, "if a:", "    return [b, a]", "return [a, b]")
          == ["a", "b"],
          "two returns keep source order, because the order is not decidable")
    check(returned_names(ma, mb, "params = [b, a]", "params.append(a)",
                         "return params") == ["a", "b"],
          "a list that grows keeps source order")
    check(returned_names(ma, mb, "return [b, helper()]") == ["a", "b"]
          and returned_names(ma, mb, "return [b, b]") == ["a", "b"]
          and returned_names(ma, mb, "return a") == ["a", "b"]
          and returned_names(ma, mb, "return build()") == ["a", "b"]
          and returned_names(ma, mb, "return") == ["a", "b"]
          and returned_names(ma, 'a = arcpy.Parameter(name="a2")', mb,
                             "return [b, a]") == ["a", "a2", "b"],
          "an unreadable return keeps source order: a helper element, a "
          "repeated element, a bare name, a call, no value, a name bound twice")

    # ---- the same, for the Output index execute has to write
    out_first = _pyt('''class Demo(object):
    def getParameterInfo(self):
        out_fc = arcpy.Parameter(name="out_fc", parameterType="Required", direction="Output")  #@
        in_fc = arcpy.Parameter(name="in_fc", parameterType="Required", direction="Input")
        return [in_fc, out_fc]

    def execute(self, parameters, messages):
        parameters[1].value = "x"
''')
    check(_silent(out_first, "PYT005"),
          "an Output built first and returned second is written at index 1, "
          "which is silent  <-- pinned defect")
    never_written = out_first.replace('parameters[1].value = "x"',
                                      'parameters[0].value = "x"')
    check(_fires(never_written, "PYT005"),
          "and the same tool fires when only index 0 is written  "
          "<-- pinned defect")

    # ---- a value set where Pro has already read it
    late_value = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        return [p0]

    def updateMessages(self, parameters):
        parameters[0].value = 3  #@
''')
    check(_fires(late_value, "PYT004"),
          "an assignment to .value inside updateMessages fires on that line")
    check(_silent(late_value.replace("parameters[0].value = 3  #@",
                                     "parameters[0].setErrorMessage('no')  #@"),
                  "PYT004"),
          "setting a message inside updateMessages is what the hook is for")
    check(_silent(late_value.replace("def updateMessages(self, parameters):",
                                     "def updateParameters(self, parameters):"),
                  "PYT004"),
          "the same assignment inside updateParameters is silent")

    # ---- an Output parameter execute forgets
    unwritten = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        p1 = arcpy.Parameter(name="out", parameterType="Derived", direction="Output")  #@
        return [p0, p1]

    def execute(self, parameters, messages):
        arcpy.AddMessage("done")
''')
    check(_fires(unwritten, "PYT005"),
          "an Output parameter execute never writes fires on its declaration")
    check(_silent(unwritten.replace('arcpy.AddMessage("done")',
                                    'parameters[1].value = "x"'), "PYT005"),
          "assigning the Output parameter in execute is silent")
    check(_silent(unwritten.replace('arcpy.AddMessage("done")',
                                    'arcpy.SetParameterAsText(1, "x")'), "PYT005"),
          "SetParameterAsText counts as writing the Output parameter")
    check(_silent(unwritten.replace('direction="Output")  #@',
                                    'direction="Input")  #@'), "PYT005"),
          "an Input parameter execute never writes is silent")

    # ---- AddError then return, the run that reports success
    soft_fail = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        return [p0]

    def execute(self, parameters, messages):
        if not parameters[0].value:
            arcpy.AddError("no input")
            return  #@
        arcpy.AddMessage("ok")
''')
    check(_fires(soft_fail, "PYT006"),
          "AddError followed by a bare return fires on the return")
    check("exits 0" not in _message_for(soft_fail, "PYT006")
          and "Raise arcpy.ExecuteError" in _message_for(soft_fail, "PYT006"),
          "the message names the fix and makes no claim about the exit code "
          "of a caller, which did not reproduce  <-- pinned defect")
    check(_silent(soft_fail.replace("            return  #@",
                                    "            raise arcpy.ExecuteError  #@"),
                  "PYT006"),
          "raising after AddError is the correct form and stays silent")
    check(_silent(soft_fail.replace('arcpy.AddError("no input")',
                                    'arcpy.AddMessage("no input")'), "PYT006"),
          "a plain message followed by a return is silent")
    check(_fires(soft_fail.replace('arcpy.AddError("no input")',
                                   'messages.addErrorMessage("no input")'), "PYT006"),
          "the messages.addErrorMessage form fires the same way")
    check(_fires(soft_fail.replace("            return  #@",
                                   "            return None  #@"), "PYT006"),
          "an explicit return None is the same defect")
    check(_silent(soft_fail.replace("            return",
                                    "            return self.cleanup()"),
                  "PYT006"),
          "a return that hands back a value is outside the documented scope "
          "and is not reported")

    # ---- isLicensed
    no_licence = _pyt('''class Demo(object):  #@
    def __init__(self):
        self.label = "x"
        self.description = "y"

    def getParameterInfo(self):
        return []

    def execute(self, parameters, messages):
        pass
''')
    check(_fires(no_licence, "PYT007"),
          "a tool class with no isLicensed fires on the class line")
    check(_silent(no_licence.replace("    def getParameterInfo(self):",
                                     "    def isLicensed(self):\n"
                                     "        return True\n\n"
                                     "    def getParameterInfo(self):"), "PYT007"),
          "a tool class that defines isLicensed is silent")

    # ---- self.tools naming a class that is not there
    ghost = _pyt(GOOD_TOOL, tools="Demo, Missing")
    check(_lines_for(ghost, "PYT008") == [9],
          "a tool name with no class fires on the self.tools line")
    check(_silent(CLEAN, "PYT008"),
          "a tool name that matches a class in the file is silent")
    twice = _pyt(GOOD_TOOL.replace("    def isLicensed(self):\n"
                                   "        return True\n\n", ""),
                 tools="Demo, Demo")
    check(_lines_for(twice, "PYT007") == _lines_for(_pyt(
        GOOD_TOOL.replace("    def isLicensed(self):\n"
                          "        return True\n\n", "")), "PYT007"),
          "a class named twice in self.tools is linted once  <-- pinned defect")

    # ---- the methods arcpy calls
    stub = _pyt('''class Demo(object):  #@
    def isLicensed(self):
        return True
''')
    check(_lines_for(stub, "PYT009") == [_marked(stub)] * 3,
          "a class with no __init__, getParameterInfo or execute fires three times")
    check(_silent(CLEAN, "PYT009"),
          "a complete tool class is silent")

    # ---- label, description, and a setting Pro dropped
    unlabelled = _pyt('''class Demo(object):  #@
    def __init__(self):
        self.canRunInBackground = False

    def getParameterInfo(self):
        return []

    def execute(self, parameters, messages):
        pass
''')
    check(_lines_for(unlabelled, "PYT010") == [_marked(unlabelled)] * 2,
          "a class with neither label nor description fires twice on the class line")
    check(_silent(CLEAN, "PYT010"),
          "a labelled tool inside a labelled Toolbox is silent")
    messages = [f.message for f in check_source(unlabelled) if f.code == "PYT010"]
    check(sorted(m.split(", so ")[1] for m in messages) ==
          ["the dialog shows the class name", "the help pane is empty"],
          "each of the two names its own consequence, not both  <-- pinned defect")
    only_label = _pyt('''class Demo(object):  #@
    def __init__(self):
        self.label = "x"

    def getParameterInfo(self):
        return []

    def execute(self, parameters, messages):
        pass
''')
    check(_message_for(only_label, "PYT010").endswith("the help pane is empty"),
          "a tool that has a label is not told its dialog shows the class name")
    check(_lines_for(unlabelled, "PYT017") == [_marked(unlabelled) + 2],
          "canRunInBackground fires on its own assignment line")
    check(_silent(CLEAN, "PYT017"),
          "a toolbox that never mentions canRunInBackground is silent")

    # ---- the signatures arcpy calls positionally
    bad_execute = _pyt('''class Demo(object):
    def getParameterInfo(self):
        return []

    def execute(self, parameters):  #@
        pass
''')
    check(_fires(bad_execute, "PYT011"),
          "execute without the messages argument fires on the def line")
    check(_silent(bad_execute.replace("def execute(self, parameters):  #@",
                                      "def execute(self, parameters, messages):  #@"),
                  "PYT011"),
          "the documented execute signature is silent")
    check(_fires(bad_execute.replace("def execute(self, parameters):  #@",
                                     "def execute(self, params, msgs):  #@"), "PYT011"),
          "execute with the right arity and the wrong names still fires")

    bad_update = _pyt('''class Demo(object):
    def getParameterInfo(self):
        return []

    def updateMessages(self, parameters, messages):  #@
        pass
''')
    check(_fires(bad_update, "PYT016"),
          "updateMessages with an extra argument fires on the def line")
    check(_silent(bad_update.replace("def updateMessages(self, parameters, messages):  #@",
                                     "def updateMessages(self, parameters):  #@"),
                  "PYT016"),
          "the documented updateMessages signature is silent")

    # ---- the Toolbox class itself
    no_toolbox = '''import arcpy


class Demo(object):
    def isLicensed(self):
        return True
'''
    check(_lines_for(no_toolbox, "PYT012") == [1],
          "a file with no Toolbox class fires once, on line 1")
    check(_silent(CLEAN, "PYT012"),
          "a file that defines Toolbox is silent")
    check(any(f.code == "PYT009" for f in check_source(no_toolbox)),
          "the other classes are still linted when Toolbox is missing")

    no_tools = '''import arcpy


class Toolbox(object):  #@
    def __init__(self):
        self.label = "t"
        self.alias = "t"
        self.description = "t"
'''
    check(_fires(no_tools, "PYT013"),
          "a Toolbox that never assigns self.tools fires on the class line")
    check(_silent(CLEAN, "PYT013"),
          "a Toolbox that assigns self.tools is silent")
    check(_lines_for(CLEAN.replace('        self.alias = "demo"\n', ""),
                     "PYT018") == [4],
          "a Toolbox with no self.alias fires on the class line")
    check(_silent(CLEAN, "PYT018"),
          "a Toolbox that assigns self.alias is silent")

    # ---- getParameterInfo that returns nothing
    no_return = _pyt('''class Demo(object):
    def getParameterInfo(self):  #@
        params = []
        params.append(arcpy.Parameter(name="a", parameterType="Required",
                                      direction="Input"))
''')
    check(_fires(no_return, "PYT014"),
          "getParameterInfo with no return fires on the def line")
    check(_silent(no_return + "        return params\n", "PYT014"),
          "getParameterInfo that returns the list it built is silent")

    # ---- values arcpy does not document
    typo = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Require", direction="Input")  #@
        return [p0]
''')
    check(_fires(typo, "PYT015"),
          "a misspelled parameterType fires on the Parameter line")
    check(_silent(typo.replace('parameterType="Require"', 'parameterType="Required"'),
                  "PYT015"),
          "a documented parameterType is silent")
    check(_fires(typo.replace('parameterType="Require", direction="Input"',
                              'parameterType="Required", direction="In"'), "PYT015"),
          "a misspelled direction fires on the Parameter line")
    check(_silent(typo.replace('parameterType="Require"', "parameterType=kind"),
                  "PYT015"),
          "a parameterType built at run time is not guessed at")

    # ---- a file that does not parse at all
    broken = "class Toolbox(object)\n    pass\n"
    check([f.code for f in check_source(broken)] == ["PYT000"],
          "a file that does not parse reports one finding and stops")
    check(check_source(broken)[0].line == 1,
          "the syntax finding carries the line the parser failed on")
    check(check_source("\ufeff" + CLEAN) == [],
          "a leading UTF-8 byte order mark is not a syntax error  <-- pinned defect")
    check(_lines_for("\ufeff" + broken, "PYT000") == [1],
          "a real syntax error behind a byte order mark still reports line 1")

    # ---- the small readers, on the shapes only an odd toolbox produces
    subscripted_call = _pyt('''class Demo(object):
    def getParameterInfo(self):
        return []

    def execute(self, parameters, messages):
        messages[0].addErrorMessage("boom")
        return
''')
    check(_silent(subscripted_call, "PYT006"),
          "a call on a subscript has no dotted name and is not read as AddError")

    no_direction = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(displayName="A", name="a", parameterType="Required")
        p1 = arcpy.Parameter(displayName="B", name="a", parameterType="Required")  #@
        return [p0, p1]
''')
    check(_fires(no_direction, "PYT002"),
          "a Parameter that omits direction is still read for its name")
    check(_silent(no_direction, "PYT015"),
          "an absent keyword is not reported as an undocumented value")

    class_attribute = _pyt('''class Demo(object):  #@
    category = "Editing"
    description = "not self.description"

    def isLicensed(self):
        return True
''')
    check(_lines_for(class_attribute, "PYT009") == [_marked(class_attribute)] * 3,
          "a class-level assignment is not mistaken for a method")
    check(len(_lines_for(class_attribute, "PYT010")) == 2,
          "a class attribute named description is not self.description")

    no_args = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Output")  #@
        return [p0]

    def updateMessages(self):
        pass

    def execute(self):
        pass
''')
    check(_silent(no_args, "PYT001"),
          "a hook that takes no parameter list is not searched for an overrun")
    check(_fires(no_args, "PYT005"),
          "an execute that takes no parameter list still leaves the Output "
          "unwritten, and is still reported for it")
    check(sorted(set(f.code for f in check_source(no_args))) ==
          ["PYT005", "PYT007", "PYT009", "PYT010", "PYT011", "PYT016"],
          "both wrong signatures and the missing method are still reported")

    star_args = _pyt('''class Demo(object):
    def getParameterInfo(self):
        return []

    def execute(self, *args, **kwargs):  #@
        pass
''')
    check(_fires(star_args, "PYT011"),
          "an execute that takes only *args still fires")
    check("execute(self, *args, **kwargs)" in _message_for(star_args, "PYT011"),
          "the message quotes the signature the file really has  <-- pinned defect")

    kwonly = _pyt('''class Demo(object):
    def getParameterInfo(self):
        return []

    def execute(self, parameters, *, messages=None):  #@
        pass
''')
    check("execute(self, parameters, *, messages)" in _message_for(kwonly, "PYT011"),
          "a keyword-only argument is quoted as keyword-only  <-- pinned defect")

    posonly = _pyt('''class Demo(object):
    def getParameterInfo(self):
        return []

    def execute(self, parameters, messages, /):
        pass
''')
    check(_silent(posonly, "PYT011"),
          "a positional-only execute is the signature arcpy calls and is "
          "silent  <-- pinned defect")
    short_posonly = posonly.replace("def execute(self, parameters, messages, /):",
                                    "def execute(self, parameters, /):  #@")
    check(_fires(short_posonly, "PYT011"),
          "a positional-only execute that is short of an argument still fires")
    check("execute(self, parameters, /)" in _message_for(short_posonly, "PYT011"),
          "the message marks the arguments as positional-only")

    computed_write = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="out", parameterType="Derived", direction="Output")  #@
        return [p0]

    def execute(self, parameters, messages):
        index = 0
        parameters[index].value = "x"
''')
    check(_fires(computed_write, "PYT005"),
          "a write through a computed index does not count as writing the Output")

    surplus = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        p1 = arcpy.Parameter(name="out", parameterType="Derived", direction="Output")
        return [p0]

    def execute(self, parameters, messages):
        arcpy.AddMessage("nothing")
''')
    check(_silent(surplus, "PYT005"),
          "a Parameter built past the end of the returned list holds no index "
          "and is not reported as unwritten")

    augmented = _pyt('''class Demo(object):
    def getParameterInfo(self):
        params = []
        params += [arcpy.Parameter(name="a", parameterType="Required",
                                   direction="Input")]
        return params

    def updateMessages(self, parameters):
        if parameters[7].value:
            pass
''')
    check(_silent(augmented, "PYT001"),
          "a list grown with += is not counted either  <-- pinned defect")

    # The name returned has to be a bare name, not a literal list, or the count
    # never reaches _literal_lengths and the assertion cannot tell a hit from a
    # miss. self.params holds three, params holds one, and the index under test
    # is only silent if the attribute was counted by mistake.
    attribute_list = _pyt('''class Demo(object):
    def getParameterInfo(self):
        self.params = [1, 2, 3]
        params = [arcpy.Parameter(name="a", parameterType="Required",
                                  direction="Input")]
        return params

    def updateMessages(self, parameters):
        if parameters[2].value:  #@
            pass
''')
    check(_fires(attribute_list, "PYT001"),
          "a literal list assigned to self.something does not become the count")

    # Two literal lists under one name, the Esri shape where a branch adds
    # parameters. The longer one is the count, so an index valid on that branch
    # is never reported.
    rebound = _pyt('''class Demo(object):
    def getParameterInfo(self):
        params = [arcpy.Parameter(name="a", parameterType="Required",
                                  direction="Input")]
        if self.extended:
            params = [arcpy.Parameter(name="a", parameterType="Required",
                                      direction="Input"),
                      arcpy.Parameter(name="b", parameterType="Optional",
                                      direction="Input"),
                      arcpy.Parameter(name="c", parameterType="Optional",
                                      direction="Input")]
        return params

    def updateMessages(self, parameters):
        if parameters[2].value:
            pass
''')
    check(_silent(rebound, "PYT001"),
          "the longest of two literal lists bound to one name is the count")
    check(_fires(rebound.replace("if parameters[2].value:",
                                 "if parameters[3].value:  #@"), "PYT001"),
          "an index past even the longest of them still fires")

    # Everything below the Parameter reader depends on it collecting only real
    # Parameter calls. A helper call in the same method used to be indistinguishable
    # from one, so the count of collected parameters is what is asserted here.
    other_calls = _pyt('''class Demo(object):
    def getParameterInfo(self):
        fields = arcpy.ListFields(self.template)
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        p0.filter.list = sorted(f.name for f in fields)
        return [p0]

    def execute(self, parameters, messages):
        parameters[0].value = "x"
''')
    collected = _collect_parameters(_methods(
        ast.parse(other_calls).body[2])["getParameterInfo"])[0]
    check([p.name for p in collected] == ["a"],
          "a helper call beside the Parameter is not collected as a parameter")
    check(_silent(other_calls, "PYT015"),
          "and it is not reported for the keywords a Parameter would have had")

    plain_assign = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        return [p0]

    def updateMessages(self, parameters):
        total = 1
        parameters[0].value = total  #@
''')
    check(_fires(plain_assign, "PYT004"),
          "an ordinary assignment beside it does not hide the .value write")

    spaced_return = _pyt('''class Demo(object):
    def getParameterInfo(self):
        return []

    def execute(self, parameters, messages):
        arcpy.AddError("no input")
        count = 1
        return  #@
''')
    check(_fires(spaced_return, "PYT006"),
          "a statement between the AddError and the return does not hide it")

    # Python 3.8 wrapped a subscript in an ast.Index node and 3.9 dropped it.
    # ast.Index still exists on this interpreter but hands back its own
    # argument, so the only way to reach the 3.8 branch is to build that shape.
    class Index(object):
        def __init__(self, value):
            self.value = value

    class Subscript38(object):
        def __init__(self, slice_):
            self.slice = slice_

    check(_const_index(Subscript38(Index(ast.Constant(value=3)))) == 3,
          "the Python 3.8 Index wrapper is unwrapped to the index inside it")
    check(_const_index(Subscript38(Index(ast.Constant(value=-1)))) is None,
          "a negative index inside a 3.8 Index wrapper is still skipped")
    check(_const_index(Subscript38(Index(ast.Constant(value=True)))) is None,
          "True is not read as the index 1")

    # ---- self.tools shapes that are not a literal list of names
    computed_tools = '''import arcpy


class Toolbox(object):
    def __init__(self):
        self.label = "t"
        self.alias = "t"
        self.description = "t"
        self.tools = discover_tools()  #@
'''
    check(_silent(computed_tools, "PYT013"),
          "self.tools built by a call is an assignment and is not reported missing")
    check(_silent(computed_tools, "PYT008"),
          "no tool name is invented from a call, so nothing is reported undefined")

    string_tool = _pyt(GOOD_TOOL, tools='Demo, "Other"')
    check(_silent(string_tool, "PYT008"),
          "a string in self.tools is not a class name and is not reported")

    # ---- the toolbox that loads, opens, and holds nothing
    # Every shape below was silent until this rule existed, and the toolbox
    # each one is modelled on opened in Pro with no tools in it, no error
    # message and no traceback.
    check(_fires(computed_tools, "PYT019"),
          "self.tools built by a factory call fires on the assignment  <-- pinned defect")
    check("EMPTY" in _message_for(computed_tools, "PYT019"),
          "the message names the empty toolbox, which is the only symptom Pro gives")
    check(_silent(CLEAN, "PYT019"),
          "a plain list of module-level class names is silent")
    check(_fires(computed_tools.replace("discover_tools()",
                                        "[_make(c) for c in CHECKS]"), "PYT019"),
          "a comprehension is the same finding as a factory call")
    check(_lines_for(_pyt(GOOD_TOOL, tools="Demo, build_tool()"), "PYT019") == [9],
          "one built entry beside a plain name still fires, on that entry")
    check(_silent(_pyt(GOOD_TOOL, tools="Demo, build_tool()"), "PYT008"),
          "a built entry is not a missing class name, so PYT008 stays out of it")
    nested_tool = '''import arcpy


class Toolbox(object):
    def __init__(self):
        self.label = "t"
        self.alias = "t"
        self.description = "t"
        self.tools = [Hidden]  #@


def register():
    class Hidden(object):
        pass
'''
    hidden_by_one = computed_tools.replace("discover_tools()", "build_all()") +         """

class Demo(object):
    def __init__(self):
        self.label = "t"
        self.description = "t"

    def getParameterInfo(self):
        return []

    def execute(self, parameters, messages):
        pass
"""
    check("PYT007" in [f.code for f in check_source(hidden_by_one)],
          "one dynamic self.tools does not hide every finding in the rest of "
          "the file behind it  <-- pinned defect")

    check(_fires(nested_tool, "PYT019"),
          "a class defined inside a function is not a tool, however it is listed")
    check(_silent(nested_tool, "PYT008"),
          "and it is not reported absent from the file, because it is in the file")

    # ---- an execute that catches everything and leaves nothing to debug
    swallowed = _pyt('''class Demo(object):
    def __init__(self):
        self.label = "Demo tool"
        self.description = "Does one thing"

    def isLicensed(self):
        return True

    def getParameterInfo(self):
        return []

    def execute(self, parameters, messages):
        try:
            run_the_work(parameters)
        except Exception:  #@
            messages.addErrorMessage("the tool failed")
''')
    check(_fires(swallowed, "PYT020"),
          "a broad except that reports no traceback fires on the handler")
    check("traceback" in _message_for(swallowed, "PYT020"),
          "the message names the traceback, which is the thing that is missing")
    check(_fires(swallowed.replace("except Exception:  #@", "except:  #@"), "PYT020"),
          "a bare except is the same finding")
    check(_fires(swallowed.replace("except Exception:  #@",
                                   "except (ValueError, Exception):  #@"), "PYT020"),
          "Exception inside a tuple of caught types is still the broad catch")
    check(_silent(swallowed.replace("except Exception:  #@", "except KeyError:  #@"),
                  "PYT020"),
          "a narrow except is deliberate control flow and is not reported")
    check(_silent(swallowed.replace('messages.addErrorMessage("the tool failed")',
                                    "messages.addErrorMessage(traceback.format_exc())"),
                  "PYT020"),
          "the same handler is silent once it reports the traceback")
    check(_silent(swallowed.replace('messages.addErrorMessage("the tool failed")',
                                    'logging.exception("the tool failed")'), "PYT020"),
          "logging.exception writes the traceback too, so it is silent")
    check(_silent(swallowed.replace('messages.addErrorMessage("the tool failed")',
                                    "messages.addErrorMessage(format_exc())"), "PYT020"),
          "format_exc imported by name reports the traceback just as well")
    bound_exception = swallowed.replace(
        "except Exception:  #@", "except Exception as exception:  #@").replace(
        'messages.addErrorMessage("the tool failed")',
        'messages.addErrorMessage("failed: %s" % exception)')
    check(_fires(bound_exception, "PYT020"),
          "an exception bound as the name exception and only formatted into "
          "the message is not a traceback  <-- pinned defect")
    check(_silent(swallowed.replace('messages.addErrorMessage("the tool failed")',
                                    'exception("the tool failed")'), "PYT020"),
          "exception() imported from logging is called, so it is silent")
    check(_silent(swallowed.replace('messages.addErrorMessage("the tool failed")',
                                    'raise arcpy.ExecuteError("failed")'), "PYT020"),
          "a handler that re-raises is silent, because Pro is then told")
    # The shape the rule must not fire on: the handler lives in one shared
    # wrapper and every execute hands the work to it. That is the fix, not the
    # defect, and a rule that reported it would be turned off within a day.
    delegated = swallowed.replace('''        try:
            run_the_work(parameters)
        except Exception:  #@
            messages.addErrorMessage("the tool failed")
''', '''        return _guard(lambda: run_the_work(parameters), messages)  #@
''')
    check(_silent(delegated, "PYT020"),
          "an execute that hands the work to a shared wrapper holds no handler")
    check(_silent(CLEAN, "PYT020"),
          "an execute with no try at all is not reported")

    # ---- sys.path pinned to one absolute path
    pinned_path = r'''import os
import sys

sys.path.insert(0, r"C:\GIS\shared")  #@
''' + CLEAN
    check(_fires(pinned_path, "PYT021"),
          "one absolute path inserted into sys.path fires on that line")
    check("C:" in _message_for(pinned_path, "PYT021"),
          "the message quotes the path, and quotes it on Linux too, where "
          "os.path.isabs would call it relative  <-- pinned defect")
    check("\\\\" not in _message_for(pinned_path, "PYT021"),
          "the path in the message is the path, not a repr of it with every "
          "backslash doubled  <-- pinned defect")
    check(_fires(pinned_path.replace(r'sys.path.insert(0, r"C:\GIS\shared")',
                                     r'sys.path.append(r"\\fileserver\gis\shared")'),
                 "PYT021"),
          "append is the same finding as insert, and a UNC path is absolute")
    check(_fires(pinned_path.replace(r'sys.path.insert(0, r"C:\GIS\shared")',
                                     'sys.path.insert(0, "/opt/gis/shared")'), "PYT021"),
          "a POSIX absolute path fires on Windows too")
    check(_silent(pinned_path.replace(r'sys.path.insert(0, r"C:\GIS\shared")',
                                      'sys.path.insert(0, "checks")'), "PYT021"),
          "a relative path is portable and is not reported")
    check(_silent(pinned_path.replace(r'sys.path.insert(0, r"C:\GIS\shared")',
                                      "sys.path.insert()"), "PYT021"),
          "a call with no path argument is not a finding and does not raise")
    check(_silent(pinned_path.replace(r'sys.path.insert(0, r"C:\GIS\shared")',
                                      r'other.setdefault(0, r"C:\GIS")'), "PYT021"),
          "an absolute path given to something other than sys.path is not this rule")
    # The form this rule exists to point at: the folder beside the toolbox
    # wins, the shared copy is the fallback, and neither path is written down.
    local_first = r'''import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
PKG_ROOT = next((p for p in (_HERE, os.path.join(os.path.dirname(_HERE), "_shared"))
                 if os.path.isdir(os.path.join(p, "checks"))), _HERE)
if PKG_ROOT not in sys.path:
    sys.path.insert(0, PKG_ROOT)  #@
''' + CLEAN
    check(_silent(local_first, "PYT021"),
          "the local-first-then-shared form is the fix, and stays silent")
    check(check_source(local_first) == [],
          "and that whole toolbox is still clean, not clean apart from one rule")

    # ---- a path literal whose backslash the parser ate
    # The defect is invisible in the source line: "C:\0987.gdb" reads as a
    # path and is C:, a NUL byte, then 987.gdb. Reproduced before the rule
    # was written -- len() is 10, not 11, and ruff --select ALL --isolated
    # reports only D100 and CPY001 on the same file.
    mangled = r"""import arcpy

GDB = "C:\0987.gdb"  #@
""" + CLEAN
    check(_fires(mangled, "PYT022"),
          "a path literal holding a valid escape fires on that line")
    check("chr(0)" in _message_for(mangled, "PYT022"),
          "the message names the character the escape left behind, so the "
          "reader can see why a path that looks right does not open")
    check(_silent(mangled.replace(r'"C:\0987.gdb"', r'r"C:\0987.gdb"'),
                  "PYT022"),
          "the raw string spelling of the same path is the fix, and is silent")
    check(_silent(mangled.replace(r'"C:\0987.gdb"', r'"C:\\0987.gdb"'),
                  "PYT022"),
          "the doubled backslash spelling is the other fix, and is silent")
    # The load-bearing case, and the reason this rule reads the value ast
    # decoded instead of scanning the source for backslashes. A hand-written
    # scanner reads \0 and stops, and reports chr(0) followed by a literal 7.
    # Python reads \07 as one escape, and the character is chr(7).
    octal = mangled.replace(r'"C:\0987.gdb"', r'"C:\07Streets.shp"')
    check(_fires(octal, "PYT022"),
          "a three character octal escape fires as well as a one character one")
    check("chr(7)" in _message_for(octal, "PYT022"),
          "an octal escape is read whole, so the character is chr(7), not "
          "chr(0) followed by a 7  <-- pinned defect")
    check(_fires(mangled.replace(r'"C:\0987.gdb"',
                                 r'"\\fileserver\gis\007_streets"'), "PYT022"),
          "a UNC path loses its separator the same way and fires the same rule")
    check(_silent(mangled.replace(r'"C:\0987.gdb"', r'"col1\tcol2"'), "PYT022"),
          "a tab separated header is not path shaped, so the tab is not a "
          "consumed separator and nothing is reported")
    check(_silent(mangled.replace(r'"C:\0987.gdb"', r'"loaded\n"'), "PYT022"),
          "a newline in a message string is not this rule")
    check(_silent(mangled.replace(r'"C:\0987.gdb"',
                                  r'"""Copy a .gdb\nsomewhere else."""'),
                  "PYT022"),
          "a docstring that mentions a geodatabase and holds a newline stays "
          "silent, which an extension list in the shape test did not  "
          "<-- pinned defect")
    unc_doc = mangled.replace(
        r'"C:\0987.gdb"', r'"""Read a share such as \\\\server\\share.' + "\n"
        + '\nReturns rows."""')
    check(r"\\server" in unc_doc and _silent(unc_doc, "PYT022"),
          "a multi-line docstring that quotes a UNC example is not a mangled "
          "path  <-- pinned defect")
    check(_fires(mangled.replace(r'"C:\0987.gdb"',
                                 r'"\\file server\gis\007_streets"'), "PYT022"),
          "a UNC path with a space in the server name still fires")
    check(_fires(mangled.replace(r'"C:\0987.gdb"', r'"data\new\sub.shp"'),
                 "PYT022"),
          "a relative path with a surviving backslash and no space still fires")
    check(_fires(mangled.replace(r'"C:\0987.gdb"', r'"D:\new_data"'), "PYT022"),
          "a drive letter whose separator became a newline fires")
    check(_silent(mangled.replace(r'"C:\0987.gdb"', '"A: loaded\\n"'), "PYT022"),
          "a label such as A: followed by a newline is not a drive")
    check(_silent(CLEAN, "PYT022"),
          "a toolbox with no path literal in it is not reported")

    # ---- an entry point that cannot report failure
    # The disaster pytlint is named for, on the other extension. Reproduced by
    # execution before the rule was written: the script below raises, logging
    # writes the whole traceback to the console, and the process exits 0.
    nightly = """import logging


def main():
    try:
        rebuild_indexes()
    except Exception as exc:  #@
        logging.error("maintenance failed: %s", exc, exc_info=True)


if __name__ == "__main__":
    main()
"""
    check(_fires(nightly, "PYT023"),
          "a handler that logs the failure with a full traceback and returns "
          "still fires, because the log is not the exit code  <-- pinned defect")
    check("exit" in _message_for(nightly, "PYT023"),
          "the message is about the exit code, not about the logging")
    # The wrong fix a maintainer reaches for is to decide this rule the way
    # PYT020 decides its own: by asking whether the traceback was reported.
    # PYT020 asks whether the person holding the failure has a line number.
    # This rule asks whether the scheduler was told. A handler can answer yes
    # to the first and no to the second, and the file that started this rule
    # is exactly that file, so TRACEBACK_CALLS is deliberately not consulted.
    check(_fires(nightly.replace(
        'logging.error("maintenance failed: %s", exc, exc_info=True)',
        "traceback.print_exc()"), "PYT023"),
          "a handler that prints the whole traceback still fires, so widening "
          "TRACEBACK_CALLS cannot silence this rule  <-- pinned defect")
    check(_silent(nightly.replace(
        'logging.error("maintenance failed: %s", exc, exc_info=True)',
        'logging.exception("failed")\n        raise'), "PYT023"),
          "a handler that re-raises is silent, because the process then ends "
          "non-zero and the scheduler sees it")
    check(_silent(nightly.replace(
        'logging.error("maintenance failed: %s", exc, exc_info=True)',
        'logging.error("failed")\n        sys.exit(1)'), "PYT023"),
          "sys.exit(1) is the other way to tell the scheduler, and is silent")
    check(_fires(nightly.replace(
        'logging.error("maintenance failed: %s", exc, exc_info=True)',
        'logging.error("failed")\n        sys.exit(0)'), "PYT023"),
          "sys.exit(0) exits, and exits clean, so it is the same lie and fires")
    check(_silent(nightly.replace("    except Exception as exc:  #@",
                                  "    except ValueError as exc:  #@"), "PYT023"),
          "a narrow except is deliberate control flow and is not this rule")
    check(_silent(nightly.replace(
        '\nif __name__ == "__main__":\n    main()\n', ""), "PYT023"),
          "a module with no __main__ guard is imported by something else, so "
          "its exit code is not its own and it is not an entry point")
    # The shape that made a per-handler version of this rule unusable. The
    # inner handler is quiet, and two lines later the outer one re-raises, so
    # the process does exit non-zero and nothing here is wrong.
    retry = """import logging


def main():
    try:
        rebuild_indexes()
    except Exception:
        try:
            restart_service()
        except Exception:  #@
            logging.error("could not restart")
        raise


if __name__ == "__main__":
    main()
"""
    check(_silent(retry, "PYT023"),
          "a quiet inner handler inside a retry block whose outer handler "
          "re-raises is silent  <-- pinned defect")
    check(len([f for f in check_source(nightly) if f.code == "PYT023"]) == 1,
          "the verdict is about the file, so a file gets one finding and not "
          "one per handler")
    check(_silent(CLEAN, "PYT023"),
          "a toolbox has no __main__ guard, so this rule never fires on one")
    check(RULE_SEVERITY["PYT023"] == "error" and RULE_SEVERITY["PYT022"] == "error",
          "both new rules are errors, because both are certain breakage")

    # ---- script mode
    check(set(SCRIPT_CODES) <= set(ALL_CODES),
          "every code kept under --script is a rule this tool implements")
    check("PYT012" in [f.code for f in check_source(nightly)],
          "a plain .py has no Toolbox class, so the default mode reports "
          "PYT012 on it -- that finding is the barrier --script removes")
    script_findings = [f.code for f in check_source(nightly, script=True)]
    check("PYT023" in script_findings and "PYT012" not in script_findings,
          "--script keeps the entry point finding and drops the toolbox one")
    check(check_source(CLEAN, script=True) == [],
          "a toolbox read as a script reports nothing, rather than reporting "
          "its toolbox rules under a mode that does not mean them")
    check([f.code for f in check_source(mangled, script=True)] == ["PYT022"],
          "PYT022 is neither a script rule nor a toolbox rule, so it survives "
          "both modes")

    # ---- a write flag a typed prefix can reach
    # Each fixture below is also run for real, through the argparse on this
    # interpreter, so the rule's verdict and the parser's behaviour are pinned
    # side by side. These are the self-test's own sources, not a toolbox.
    unguarded = '''import argparse


def build():
    ap = argparse.ArgumentParser(prog="tool")  #@
    ap.add_argument("--apply", action="store_true")
    return ap
'''
    guarded = unguarded.replace('prog="tool")', 'prog="tool", allow_abbrev=False)')

    def prefix_writes(source, argv):
        """True when argv reaches --apply through the fixture's own parser."""
        namespace = {}
        exec(compile(source, "<fixture>", "exec"), namespace)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                return namespace["build"]().parse_args(argv).apply is True
        except SystemExit:
            return False

    check(_fires(unguarded, "PYT024"),
          "a parser that defines --apply without allow_abbrev=False fires on "
          "the parser line")
    check(all(prefix_writes(unguarded, [prefix])
              for prefix in ("--ap", "--app", "--appl")),
          "that parser, run for real, reads --ap, --app and --appl as --apply")
    check(_silent(guarded, "PYT024"),
          "the same parser with allow_abbrev=False is silent")
    check(not prefix_writes(guarded, ["--ap"]) and prefix_writes(guarded, ["--apply"]),
          "the guarded parser, run for real, refuses --ap and still takes --apply")
    message = _message_for(unguarded, "PYT024")
    check("--apply at line %d" % (_marked(unguarded) + 1) in message
          and "ArgumentParser()" in message,
          "the message names the line --apply is defined on and the call to fix")
    check(_fires(unguarded.replace('prog="tool")', 'prog="tool", allow_abbrev=True)'),
                 "PYT024"),
          "allow_abbrev=True written out is the default, and fires")
    check(_silent(unguarded.replace('prog="tool")', 'prog="tool", allow_abbrev=ABBREV)'),
                  "PYT024"),
          "allow_abbrev given a name is not decidable, so it is not guessed at")
    check(_silent(unguarded.replace('prog="tool")', "**PARSER_OPTIONS)"), "PYT024"),
          "a **kwargs splat may carry the guard, so it is not guessed at")
    check(_silent(unguarded.replace('"--apply"', '"--list"'), "PYT024"),
          "a parser with no --apply has no write to reach, and is silent")
    check(_silent(unguarded.replace('"--apply"', '"--apply-all"'), "PYT024"),
          "--apply-all is a different flag, so the exact spelling is required")
    check(_silent(unguarded.replace('ap.add_argument("--apply"',
                                    'ap.add_argument("-a"'), "PYT024")
          and _fires(unguarded.replace('ap.add_argument("--apply"',
                                       'ap.add_argument("-a", "--apply"'), "PYT024"),
          "--apply is found as the second option string of the same argument")
    twice = unguarded.replace('    return ap\n',
                              '    ap.add_argument("--apply", dest="again")\n'
                              '    return ap\n')
    check("--apply at line %d" % (_marked(twice) + 1) in _message_for(twice, "PYT024")
          and len(_lines_for(twice, "PYT024")) == 1,
          "--apply added twice to one parser is one finding, at the first line")
    annotated = unguarded.replace("ap = argparse.ArgumentParser(",
                                  "ap: argparse.ArgumentParser = argparse.ArgumentParser(")
    check(_fires(annotated, "PYT024"),
          "an annotated assignment binds the parser the same way")

    # A subparser is an ArgumentParser of its own. Its options are parsed by
    # it, with its own allow_abbrev, so a guarded parent does not reach it.
    subparser = '''import argparse


def build():
    ap = argparse.ArgumentParser(prog="tool", allow_abbrev=False)
    commands = ap.add_subparsers(dest="command")
    run = commands.add_parser("run")  #@
    run.add_argument("--apply", action="store_true")
    return ap
'''
    check(_fires(subparser, "PYT024"),
          "a subparser that defines --apply fires, even under a guarded "
          "parent  <-- pinned defect")
    check(prefix_writes(subparser, ["run", "--ap"]),
          "and run for real, the guarded parent does not stop run --ap from "
          "reaching --apply")
    sub_guarded = subparser.replace('add_parser("run")',
                                    'add_parser("run", allow_abbrev=False)')
    check(_silent(sub_guarded, "PYT024")
          and not prefix_writes(sub_guarded, ["run", "--ap"]),
          "allow_abbrev=False on add_parser itself is the fix, run for real")
    check("add_parser()" in _message_for(subparser, "PYT024"),
          "the message names add_parser, which is where the fix goes")

    # A group is not a parser. Its options are parsed by the parser that made
    # it, so that parser's allow_abbrev is the one that counts.
    grouped = '''import argparse


def build():
    ap = argparse.ArgumentParser(prog="tool")  #@
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    return ap
'''
    check(_fires(grouped, "PYT024") and prefix_writes(grouped, ["--ap"]),
          "--apply inside a mutually exclusive group is reported on the parser "
          "that owns the group, and run for real the prefix reaches it")
    grouped_safe = grouped.replace('prog="tool")', 'prog="tool", allow_abbrev=False)')
    check(_silent(grouped_safe, "PYT024")
          and not prefix_writes(grouped_safe, ["--ap"]),
          "the guard on the owning parser covers the group, run for real")
    check(_fires(grouped.replace("add_mutually_exclusive_group()",
                                 'add_argument_group("write")'), "PYT024"),
          "an argument group is read the same way")

    on_self = '''import argparse


class Tool(object):
    def __init__(self):
        self.parser = argparse.ArgumentParser()  #@
        self.parser.add_argument("--apply", action="store_true")
'''
    check(_fires(on_self, "PYT024"),
          "a parser held on self.parser is followed like a plain name")

    # The shape the first version of this rule passed: a subclass that only
    # changes error(), built under its own name. Found by running the rule
    # over real tools from before they were fixed.
    subclassed = '''import argparse


def build():
    ap = _Parser(prog="tool")  #@
    ap.add_argument("--apply", action="store_true")
    return ap


class _Base(argparse.ArgumentParser):
    pass


class _Parser(_Base):
    def error(self, message):
        raise SystemExit(message)
'''
    check(_fires(subclassed, "PYT024") and prefix_writes(subclassed, ["--ap"]),
          "a parser built from an ArgumentParser subclass fires, and run for "
          "real it reads --ap as --apply  <-- pinned defect")
    check("_Parser()" in _message_for(subclassed, "PYT024"),
          "the message names the subclass, which is the call to fix")
    base_class = "class _Base(argparse.ArgumentParser):\n    pass\n"
    base_last = subclassed.replace(base_class + "\n\n", "") + "\n\n" + base_class
    check(base_last.index("_Base(arg") > base_last.index("_Parser(_Base)")
          and _fires(base_last, "PYT024"),
          "a subclass of a subclass is found when the base is written last")
    sub_safe = subclassed.replace('_Parser(prog="tool")',
                                  '_Parser(prog="tool", allow_abbrev=False)')
    check(_silent(sub_safe, "PYT024") and not prefix_writes(sub_safe, ["--ap"]),
          "allow_abbrev=False passed to the subclass is the fix, run for real")
    own_init = subclassed.replace("    pass\n",
                                  "    def __init__(self, **kw):\n"
                                  "        kw['allow_abbrev'] = False\n"
                                  "        super().__init__(**kw)\n")
    check(_silent(own_init, "PYT024") and not prefix_writes(own_init, ["--ap"]),
          "a subclass with its own __init__ may set the guard there, so its "
          "call site is not reported, and this one does refuse --ap")
    plain_init = subclassed.replace("    pass\n",
                                    "    def __init__(self, **kw):\n"
                                    "        kw.setdefault('description', 'x')\n"
                                    "        super().__init__(**kw)\n")
    check(_fires(plain_init, "PYT024") and prefix_writes(plain_init, ["--ap"]),
          "a subclass whose own __init__ never names allow_abbrev is reported, "
          "and run for real it reads --ap as --apply  <-- pinned defect")
    check(_silent(plain_init.replace("super().__init__(**kw)",
                                     "super().__init__(allow_abbrev=False, **kw)"),
                  "PYT024"),
          "the same __init__ passing allow_abbrev=False to super() is silent")
    check(_silent(plain_init.replace("super().__init__(**kw)",
                                     "self.allow_abbrev = False"), "PYT024"),
          "and so is one that assigns the attribute")

    # Names are tracked in source order, so a later binding replaces an
    # earlier one. Each of these is a shape a real file holds.
    rebound = '''import argparse


def first():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list")


def second():
    ap = argparse.ArgumentParser(allow_abbrev=False)
    ap.add_argument("--apply")
'''
    check(_silent(rebound, "PYT024"),
          "two functions that each bind ap are each read against their own "
          "parser")
    handed_off = '''import argparse


def build():
    ap = argparse.ArgumentParser()
    ap = wrap(ap)
    ap.add_argument("--apply")
    shared = [argparse.ArgumentParser()]
    shared[0] = argparse.ArgumentParser()
    shared[0].add_argument("--apply")
    group = add_argument_group("loose")
    group.add_argument("--apply")
    add_argument("--apply")
'''
    check(_silent(handed_off, "PYT024"),
          "a name rebound to something else, a parser in a list, and calls "
          "that are not methods of a known parser are not guessed at")

    check(RULE_SEVERITY["PYT024"] == "warning",
          "PYT024 is a warning, because a missing guard breaks nothing until "
          "somebody types the prefix")
    check(set(OPTIONAL_CODES) <= set(ALL_CODES) and "PYT024" in SCRIPT_CODES,
          "the optional code is a real rule and survives --script")
    gated = check_source(unguarded, script=True)
    check([f.code for f in gated] == ["PYT024"]
          and filter_findings(gated) == []
          and filter_findings(gated, select={"PYT024"}) == gated
          and filter_findings(gated, select={"PYT024"}, ignore={"PYT024"}) == [],
          "an optional finding is dropped unless --select names it, and "
          "--ignore still wins")

    # ---- the file is read, not compiled for running
    escaped = _pyt(GOOD_TOOL.replace('self.label = "Demo tool"',
                                     'self.label = "Demo \\gtool"'))
    with warnings.catch_warnings(record=True) as heard:
        warnings.simplefilter("always")
        escaped_findings = check_source(escaped)
    check(heard == [] and escaped_findings == [],
          "an invalid escape in the toolbox raises no compiler warning on "
          "stderr and is not a finding  <-- pinned defect")

    # ---- the renderers
    finding = check_source(bad_index)[0]
    check(finding.as_dict()["code"] == finding.code
          and "path" not in finding.as_dict(),
          "a finding renders to a dict without a path when none is given")
    check(finding.as_dict("A.pyt")["path"] == "A.pyt",
          "the path is carried into the dict when one is given")
    check(sorted(finding.as_dict("A.pyt")) ==
          ["code", "line", "message", "path", "severity"],
          "the dict carries exactly the five documented keys")
    check(finding.code in repr(finding) and str(finding.line) in repr(finding),
          "a finding prints its own code and line")
    sample = _collect_parameters(_methods(
        ast.parse(CLEAN).body[2])["getParameterInfo"])[0][0]
    check("in_fc" in repr(sample) and "Required" in repr(sample),
          "a parameter prints its own name and type")

    # ---- the harness itself
    raises(lambda: _marked("x = 1\n"),
           "a test source with no marker is refused by the harness", AssertionError)
    # A second tally, fed one failure of each kind. If a failing assertion
    # were not counted, a red self-test could still print "0 failed".
    inner = io.StringIO()
    inner_check, inner_raises, inner_finish = _harness(inner)
    inner_check(True, "kept")
    inner_check(False, "a false condition")
    inner_raises(lambda: None, "nothing raised")
    inner_raises(lambda: 1 // 0, "the wrong exception")
    inner_status = inner_finish()
    report = inner.getvalue()
    check(inner_status == 1 and "4 assertions, 3 failed" in report
          and "FAIL  a false condition" in report
          and "FAILED: nothing raised (no error raised)" in report
          and "FAILED: the wrong exception (wrong exception" in report,
          "a failing assertion is counted as failed, and the footer says so")

    # ---- a credential in the toolbox stays in the toolbox
    # A .pyt with a hard-coded password in it is depressingly common, and the
    # findings from one get pasted into a ticket. Nothing this tool prints may
    # carry a line of the source: it quotes names, values of the two keywords it
    # checks, and signatures, and the syntax message is exc.msg, never exc.text.
    secret = "Tr0ub4dor-3-in-the-source"
    with_secret = _pyt('''class Demo(object):
    def getParameterInfo(self):
        p0 = arcpy.Parameter(name="a", parameterType="Required", direction="Input")
        return [p0]

    def updateMessages(self, parameters):
        if parameters[3].value:
            pass

    def execute(self, parameters, messages):
        arcpy.CreateDatabaseConnection_management("o", "s", "SQL_SERVER", "h",
                                                  "DATABASE_AUTH", "gis",
                                                  "SECRET")
''').replace("SECRET", secret)
    rendered = " ".join(format_finding(f, "Secrets.pyt")
                        for f in check_source(with_secret))
    check("PYT001" in rendered and secret not in rendered,
          "a password in the source reaches no finding this tool prints")
    check(secret not in json.dumps([f.as_dict("Secrets.pyt")
                                    for f in check_source(with_secret)]),
          "and none of it reaches the JSON output either")
    broken_secret = '''x = = "%s"


class Toolbox(object):
    pass
''' % secret
    check([f.code for f in check_source(broken_secret)] == ["PYT000"]
          and secret not in _message_for(broken_secret, "PYT000"),
          "the syntax message carries the parser's words, never the line it "
          "failed on")

    # ---- selecting and ignoring codes
    findings = check_source(bad_index)
    check(len(findings) > 1, "the index example trips other rules as well")
    check([f.code for f in filter_findings(findings, select={"PYT001"})] == ["PYT001"],
          "--select keeps only the named code")
    without = filter_findings(findings, ignore={"PYT001"})
    check(all(f.code != "PYT001" for f in without), "--ignore drops the named code")
    check(len(without) == len(findings) - 1, "--ignore drops nothing else")
    check(filter_findings(findings, select={"PYT001"}, ignore={"PYT001"}) == [],
          "--ignore wins over --select for the same code")
    check(filter_findings(findings) == findings, "no filter keeps everything")

    # ---- the exit code
    check(exit_code([]) == 0, "a file with no findings exits 0")
    check(exit_code(check_source(CLEAN)) == 0, "a correct toolbox exits 0")
    check(exit_code(check_source(bad_index)) == 1, "an error-severity finding exits 1")
    warnings_only = [f for f in check_source(no_licence) if f.severity == "warning"]
    check(bool(warnings_only) and exit_code(warnings_only) == 0,
          "warnings on their own exit 0")
    check(exit_code(warnings_only, strict=True) == 1, "--strict makes a warning exit 1")

    # ---- ordering and rendering
    lines = [f.line for f in check_source(bad_index)]
    check(lines == sorted(lines), "findings come out in line order")
    rendered = format_finding(check_source(bad_index)[0], "MyTools.pyt")
    check(rendered.startswith("MyTools.pyt:"), "a rendered line starts with the path")
    check(rendered.split(":")[1].isdigit(), "a rendered line carries the line number")
    check(" error: " in rendered or " warning: " in rendered,
          "a rendered line carries the severity")
    check(len(set(ALL_CODES)) == len(ALL_CODES), "no rule code is used twice")
    check(all(RULE_SEVERITY[code] in ("error", "warning") for code in ALL_CODES),
          "every rule is an error or a warning and nothing else")

    # ---- code lists
    check(parse_codes("PYT001,PYT006", "--select") == {"PYT001", "PYT006"},
          "a comma separated code list parses")
    check(parse_codes("pyt001", "--select") == {"PYT001"},
          "a lower case code is accepted")
    check(parse_codes("", "--select") == set(), "an empty code list selects nothing")
    check(parse_codes("PYT001, ,PYT006", "--select") == {"PYT001", "PYT006"},
          "a stray comma in a code list is skipped, not read as a code")
    raises(lambda: parse_codes("PYT999", "--select"), "an unknown code raises")

    # ---- argument handling
    args = _parse(["MyTools.pyt"])
    check(args.paths == ["MyTools.pyt"], "a path is read positionally")
    check(args.json is False, "--json defaults to OFF")
    check(args.strict is False, "--strict defaults to OFF")
    check(args.self_test is False, "--self-test defaults to OFF")
    check(args.list_rules is False, "--list-rules defaults to OFF")
    check(args.select is None, "--select defaults to nothing selected")
    check(args.ignore is None, "--ignore defaults to nothing ignored")
    check(_parse(["a.pyt", "--json"]).json is True, "--json is read")
    check(_parse(["a.pyt", "--strict"]).strict is True, "--strict is read")
    check(_parse(["a.pyt", "--select", "PYT001"]).select == "PYT001", "--select is read")
    check(_parse(["a.pyt", "--ignore", "PYT007"]).ignore == "PYT007", "--ignore is read")
    check(_parse(["--self-test"]).self_test is True, "--self-test is read")
    check(_parse(["--list-rules"]).list_rules is True, "--list-rules is read")
    check(_parse(["a.pyt", "b.pyt"]).paths == ["a.pyt", "b.pyt"],
          "more than one path is read")
    check(_parse([]).paths == [], "no path at all parses, and main turns it into a usage error")

    # argparse accepts a unique prefix of a long option unless allow_abbrev is off.
    # --list-rules is the longest option, so its prefix "--list-r" is the probe.
    refused = False
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            _parse(["--list-r"])
    except SystemExit as exc:
        refused = exc.code == 2
    check(refused, "a unique prefix of --list-rules is refused by the parser  <-- pinned defect")

    # ---- end to end through main(), against files on disk
    # main() is the only part of this tool that opens a file, so it is the only
    # part the assertions above cannot reach. Nothing below needs arcpy, a
    # network or a database. The files are written into a temporary directory
    # that is removed when the block ends.
    with tempfile.TemporaryDirectory(prefix="pytlint-selftest-") as tmp:

        def write(name, text):
            full = os.path.join(tmp, name)
            with open(full, "w", encoding="utf-8") as handle:
                handle.write(text)
            return full

        clean_file = write("Clean.pyt", CLEAN)
        error_file = write("Error.pyt", bad_index)
        warn_file = write("Warn.pyt", no_licence)
        broken_file = write("Broken.pyt", broken)
        not_python = write("Notes.xml", XML_FILE)
        missing_file = os.path.join(tmp, "NoSuchToolbox.pyt")
        binary_file = os.path.join(tmp, "Binary.pyt")
        with open(binary_file, "wb") as handle:
            handle.write(b"\xff\xfe\x00c\x00l\x00a\x00s\x00s")

        # A toolbox whose module level writes a file and then throws. Importing
        # it to inspect it is the thing this tool exists not to do, and the
        # sentinel is how that claim is proved instead of described.
        sentinel = os.path.join(tmp, "the-toolbox-ran.txt")
        landmine = write("Landmine.pyt", LANDMINE % sentinel)

        status, out, err = _run([clean_file])
        check(status == 0, "a clean toolbox exits 0 through main")
        check("nothing to report" in out,
              "a clean toolbox says so instead of printing nothing at all")
        check(err == "", "a clean run writes nothing to stderr")

        status, out, err = _run([warn_file])
        check(status == 0, "a warning-only toolbox exits 0 through main")
        check("PYT007 warning:" in out, "the warning is still printed")
        status, out, err = _run([warn_file, "--strict"])
        check(status == 1, "--strict turns that same warning into exit 1")

        status, out, err = _run([error_file])
        check(status == 1, "an error-severity finding exits 1 through main")
        check("PYT001 error:" in out, "the error is printed as an error")
        check(out.startswith(error_file + ":"),
              "the printed line starts with the path that was given")

        status, out, err = _run([missing_file])
        check(status == 2, "a path that is not there exits 2")
        check("cannot read" in err and out == "",
              "the read failure goes to stderr and leaves stdout empty")

        status, out, err = _run([tmp])
        check(status == 2, "a directory instead of a file exits 2")

        status, out, err = _run([binary_file])
        check(status == 2, "a file that is not text at all exits 2")

        status, out, err = _run([not_python])
        check(status == 1, "a file that is not Python is reported, not skipped")
        check("PYT000 error:" in out, "it is reported as a syntax finding")

        status, out, err = _run([broken_file])
        check(status == 1, "a toolbox with a syntax error exits 1")
        check(out.count("PYT000") == 1 and out.count("\n") == 1,
              "a syntax error reports one finding and stops, it does not crash")

        # A file that did not parse was not checked. No filter may turn that
        # into "nothing to report", or --select PYT024 --strict passes a build
        # on a file the tool could not read.
        for flags in (["--select", "PYT024", "--script", "--strict"],
                      ["--select", "PYT001,PYT002,PYT006"],
                      ["--ignore", "PYT000"]):
            status, out, err = _run([broken_file] + flags)
            check(status == 1 and out.count("PYT000") == 1,
                  "%s still reports the file that did not parse and exits 1  "
                  "<-- pinned defect" % " ".join(flags[:2]))
        nul_file = write("Nul.pyt", "x = 1\0\n")
        status, out, err = _run([nul_file])
        check(status == 1 and out.count("PYT000") == 1,
              "a NUL byte is a PYT000 finding on every Python version, never a "
              "traceback  <-- pinned defect")

        status, out, err = _run([landmine])
        check(status == 1, "a toolbox that would throw on import is still linted")
        check("PYT001 error:" in out,
              "the findings inside it are real findings, not an import error")
        check(not os.path.exists(sentinel),
              "no module-level line of the toolbox ran  <-- the headline claim")

        # ---- --json
        status, out, err = _run([error_file, "--json"])
        payload = json.loads(out)
        check(status == 1, "--json does not change the exit code")
        check(sorted(payload) == ["errors", "findings", "warnings"],
              "the JSON document carries exactly the three documented keys")
        check(payload["findings"] and all(
            sorted(row) == ["code", "line", "message", "path", "severity"]
            for row in payload["findings"]),
              "every JSON finding carries the five documented keys")
        check(payload["errors"] == len([r for r in payload["findings"]
                                        if r["severity"] == "error"]),
              "the error count matches the rows marked error")
        check(payload["warnings"] == len([r for r in payload["findings"]
                                          if r["severity"] == "warning"]),
              "the warning count matches the rows marked warning")
        check(all(row["path"] == error_file for row in payload["findings"]),
              "every JSON row carries the path it came from")
        check(json.loads(_run([clean_file, "--json"])[1])["findings"] == [],
              "a clean toolbox produces an empty findings list, not no output")

        # ---- --select and --ignore, through main and not only through the filter
        status, out, err = _run([error_file, "--select", "PYT001"])
        check(status == 1 and out.count("PYT001") == out.count("PYT"),
              "--select prints the named code and nothing else")
        status, out, err = _run([error_file, "--select", "PYT007"])
        check(status == 0, "--select down to a warning drops the exit code to 0")
        status, out, err = _run([error_file, "--ignore", "PYT001"])
        check("PYT001" not in out and "PYT" in out,
              "--ignore drops the named code and keeps the rest")
        status, out, err = _run([error_file, "--select", "pyt001,PYT007"])
        check("PYT001" in out and "PYT007" in out,
              "--select reads a lower case code in a list")
        status, out, err = _run([error_file, "--select", "PYT001",
                                 "--ignore", "PYT001"])
        check(status == 0 and "nothing to report" in out,
              "selecting and ignoring the same code leaves nothing")

        # ---- more than one path at a time
        status, out, err = _run([clean_file, error_file])
        check(status == 1, "the worst exit code of several files wins")
        check(_run([error_file, clean_file])[0] == 1
              and _run([missing_file, clean_file])[0] == 2,
              "and it wins whichever position it is in  <-- pinned defect")
        check(error_file in out and clean_file not in out,
              "a file with nothing to report stays quiet beside one that has "
              "findings, so the output is only the lines to act on")
        status, out, err = _run([error_file, missing_file])
        check(status == 2,
              "a file that cannot be read outranks a finding in one that could")
        check("PYT001" in out,
              "the readable file is still reported when another one failed")
        status, out, err = _run([clean_file, clean_file])
        check("2 file(s) checked" in out, "the count in the summary is the file count")

        # ---- usage errors
        check(_run([])[0] == 64, "no path at all is a usage error")
        check(_run([clean_file, "--select", "PYT999"])[0] == 64,
              "an unknown code in --select is a usage error")
        check(_run([clean_file, "--ignore", "PYT999"])[0] == 64,
              "an unknown code in --ignore is a usage error")
        check("--list-rules" in _run([clean_file, "--ignore", "XX"])[2],
              "the usage error names the flag that can list the real codes")

        # ---- --list-rules
        status, out, err = _run(["--list-rules"])
        check(status == 0, "--list-rules exits 0")
        check(all(code in out for code in ALL_CODES),
              "--list-rules prints every rule this tool implements")
        check(out.count("\n") == len(RULES),
              "--list-rules prints one line per rule and nothing else")
        check(all(severity in out and text in out
                  for _, severity, text in RULES),
              "--list-rules prints the severity and the rule beside each code, "
              "not the code on its own")

        # ---- a byte order mark on disk, which is how Windows editors save one
        bom_file = os.path.join(tmp, "Bom.pyt")
        with open(bom_file, "wb") as handle:
            handle.write(b"\xef\xbb\xbf" + CLEAN.encode("utf-8"))
        check(_run([bom_file])[0] == 0,
              "a toolbox saved with a byte order mark still reads as clean")

        # ---- the optional rule, through main
        writer = write("writer.py", unguarded)
        status, out, err = _run([writer, "--script"])
        check(status == 0 and "nothing to report" in out,
              "PYT024 stays out of the default output, because it is optional")
        status, out, err = _run([writer, "--script", "--select", "PYT024"])
        check(status == 0 and out.startswith(writer + ":%d: PYT024 warning:"
                                             % _marked(unguarded)),
              "--select PYT024 turns it on, as a warning that exits 0")
        check(_run([writer, "--script", "--select", "PYT024", "--strict"])[0] == 1,
              "--select PYT024 --strict is the gate that fails a build on it")

    return finish()


# ------------------------------------------------------------------------ cli

def _parse(argv):
    ap = argparse.ArgumentParser(
        prog="pytlint.py",
        description="Static analysis for ArcGIS Python toolboxes. Reads the "
                    "file with ast and never imports it.",
        epilog="This tool only reads. It never edits a toolbox, so there is "
               "nothing here to guard behind --apply.",
        allow_abbrev=False,
    )
    ap.add_argument("paths", nargs="*", help=".pyt files to check")
    ap.add_argument("--script", action="store_true",
                    help="the paths are plain .py entry points, not toolboxes. "
                         "Drops every Toolbox rule and keeps PYT000, PYT021, "
                         "PYT022, PYT023 and the optional PYT024.")
    ap.add_argument("--json", action="store_true",
                    help="machine readable output on stdout")
    ap.add_argument("--select",
                    help="comma separated codes to report, to the exclusion of "
                         "every other code")
    ap.add_argument("--ignore",
                    help="comma separated codes to drop. Applied after --select.")
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 on a warning as well as on an error. Off by "
                         "default, so a warning never breaks a build that did "
                         "not ask for it.")
    ap.add_argument("--list-rules", dest="list_rules", action="store_true",
                    help="print every rule code and exit")
    ap.add_argument("--self-test", dest="self_test", action="store_true",
                    help="run the offline assertions and exit")
    return ap.parse_args(argv)


def main(argv=None):
    args = _parse(sys.argv[1:] if argv is None else argv)

    if args.self_test:
        return self_test()

    if args.list_rules:
        for code, severity, text in RULES:
            print("%s  %-7s  %s" % (code, severity, text))
        return 0

    if not args.paths:
        print("error: give at least one .pyt path. Use --self-test to verify "
              "the tool without a toolbox.", file=sys.stderr)
        return 64

    try:
        select = parse_codes(args.select, "--select")
        ignore = parse_codes(args.ignore, "--ignore")
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 64

    status = 0
    collected = []
    for raw in args.paths:
        path = Path(raw)
        try:
            source = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            print("error: cannot read %s: %s" % (path, exc), file=sys.stderr)
            status = max(status, 2)
            continue

        findings = filter_findings(check_source(source, args.script),
                                   select, ignore)
        collected.append((path, findings))
        status = max(status, exit_code(findings, args.strict))

    if args.json:
        rows = []
        for path, findings in collected:
            rows.extend(f.as_dict(path) for f in findings)
        print(json.dumps({
            "findings": rows,
            "errors": len([r for r in rows if r["severity"] == "error"]),
            "warnings": len([r for r in rows if r["severity"] == "warning"]),
        }, indent=2))
        return status

    printed = 0
    for path, findings in collected:
        for finding in findings:
            print(format_finding(finding, path))
            printed += 1
    if printed == 0 and collected:
        print("%d file(s) checked, nothing to report." % len(collected))
    return status


# ponytail: the false branch of this guard is an import, and --self-test runs
# the file as a script, so coverage reports this one branch partial.
if __name__ == "__main__":
    sys.exit(main())
