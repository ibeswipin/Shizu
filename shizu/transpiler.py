# Shizu Copyright (C) 2023-2026  Ibeswipin

# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.

# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Static AST recombination of Heroku/Hikka modules into native Shizu modules.

This is not a runtime compatibility shim. ``transpile`` parses the source,
rewrites the syntax tree with :class:`ast.NodeTransformer` and re-emits it with
:func:`ast.unparse`. The result is a plain Shizu module that the regular loader
pipeline executes natively.

Two target engines are produced automatically:

* ``pyrogram``  — light modules (commands, text, args, replies, db, configs).
* ``telethon``  — modules that use fresh TL layers / raw ``client(...)`` calls.

The original Heroku source is never mutated; callers keep it for SHA-256 pinning
and update diffs while the recombined source is what gets executed and saved.
"""

import ast
import re
from dataclasses import dataclass, field

ENGINE_PYROGRAM = "pyrogram"
ENGINE_TELETHON = "telethon"

# ``(engine, human label)`` for the load report.
ENGINE_LABELS = {
    ENGINE_PYROGRAM: "Pyrogram",
    ENGINE_TELETHON: "Shizu-Telethon",
}

# Validators that already exist in ``shizu.loader.validators`` and are safe to
# keep verbatim. Anything else is downgraded to a safe default.
_SAFE_VALIDATORS = frozenset(
    {
        "String",
        "Series",
        "Boolean",
        "Integer",
        "Float",
        "Choice",
        "MultiChoice",
        "Union",
        "NoneType",
        "Hidden",
        "IsPremium",
        "Link",
        "Button",
        "RegExp",
        "Emoji",
        "TelegramID",
        "EntityLike",
    }
)

# ``# requires:`` / ``# required:`` / ``# meta ...`` lines survive recombination
# because ``ast.unparse`` discards comments; they are re-attached verbatim.
_META_KEEP_RE = re.compile(r"^\s*#\s*(?:requires|required|meta)\b", re.I)
_SCOPE_DROP_RE = re.compile(r"^\s*#\s*scope:\s*(?:heroku_only|hikka_only)\b", re.I)
_NAME_RE = re.compile(r"""["']name["']\s*:\s*["']([^"']+)["']""")
_AUTHOR_RE = re.compile(r"""["']author["']\s*:\s*["']([^"']+)["']""")

# TL package rewrites: Heroku's vendored layer -> the Telethon layer in the env.
_TL_MODULE_MAP = {
    "heroku.tl": "telethon.tl",
    "heroku_new.tl": "telethon.tl",
    "heroku.errors": "telethon.errors",
    "heroku_new.errors": "telethon.errors",
}

# Userbot framework imports that collapse into ``shizu``.
_FRAMEWORK_MODULES = frozenset({"heroku", "hikka"})

# Dangerous constructs that third-party modules must not use.
# When detected, the module is flagged for safe-mode isolation or blocking.
_DANGEROUS_IMPORTS = frozenset(
    {
        "os",
        "subprocess",
        "shutil",
        "socket",
        "ctypes",
        "multiprocessing",
        "threading",
        "builtins",
    }
)
_DANGEROUS_CALLS = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "open",
        "input",
        "breakpoint",
    }
)
_DANGEROUS_ATTRS = frozenset(
    {
        "__class__",
        "__bases__",
        "__subclasses__",
        "__globals__",
        "__builtins__",
        "__import__",
        "__code__",
        "__closure__",
        "__dict__",
        "__module__",
        "__name__",
        "__qualname__",
    }
)


@dataclass
class SafetyReport:
    """Result of scanning module source for dangerous constructs."""

    safe: bool
    blocked: bool
    reasons: list[str]


class SafetyScanner(ast.NodeVisitor):
    """Walks the AST and flags dangerous constructs."""

    def __init__(self) -> None:
        self.reasons: list[str] = []
        self.blocked = False

    def _add(self, node, message: str) -> None:
        lineno = getattr(node, "lineno", 0)
        self.reasons.append(f"line {lineno}: {message}")
        self.blocked = True

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".")[0]
            if root in _DANGEROUS_IMPORTS:
                self._add(node, f"importing {alias.name} is not allowed")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            root = node.module.split(".")[0]
            if root in _DANGEROUS_IMPORTS:
                self._add(node, f"from {node.module} import ... is not allowed")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = ""
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        if name in _DANGEROUS_CALLS:
            self._add(node, f"calling {name}() is not allowed")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in _DANGEROUS_ATTRS:
            self._add(node, f"accessing {node.attr} is not allowed")
        self.generic_visit(node)


def scan_safety(source: str) -> SafetyReport:
    """Scan module source for dangerous constructs.

    Returns a SafetyReport with ``safe=False`` when dangerous code is found.
    ``blocked=True`` means the module must not be loaded at all.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return SafetyReport(safe=True, blocked=False, reasons=[])
    scanner = SafetyScanner()
    scanner.visit(tree)
    return SafetyReport(
        safe=not scanner.blocked,
        blocked=scanner.blocked,
        reasons=scanner.reasons,
    )


@dataclass
class TranspileResult:
    """Outcome of :func:`transpile`."""

    source: str
    engine: str
    ported: bool
    replacements: list[str] = field(default_factory=list)
    original: str = ""

    @property
    def label(self) -> str:
        return ENGINE_LABELS.get(self.engine, self.engine)


def _module_target(module: str | None, level: int) -> tuple[str | None, int]:
    """Map a ``from`` module to its Shizu/Telethon target and import level."""
    if module is None:
        # ``from .. import loader, utils`` -> ``from shizu import loader, utils``
        return ("shizu", 0) if level >= 2 else (None, level)
    if module in _TL_MODULE_MAP:
        return _TL_MODULE_MAP[module], 0
    for prefix, target in _TL_MODULE_MAP.items():
        if module.startswith(prefix + "."):
            return target + module[len(prefix) :], 0
    if module in _FRAMEWORK_MODULES:
        return "shizu", 0
    for framework in _FRAMEWORK_MODULES:
        if module.startswith(framework + "."):
            rest = module[len(framework) + 1 :]
            # ``heroku.inline``/``heroku.utils`` are Shizu submodules, but
            # ``hikka.tl``/``heroku.tl`` are the Telegram layer.
            if rest == "tl" or rest.startswith("tl."):
                return "telethon." + rest, 0
            return "shizu." + rest, 0
    if module in ("hikkatl", "herokutl") or module.startswith(
        ("hikkatl.", "herokutl.")
    ):
        for lib in ("hikkatl", "herokutl"):
            if module == lib or module.startswith(lib + "."):
                return "telethon" + module[len(lib) :], 0
    return module, level


def is_shizu_native(source: str) -> bool:
    """True when the source is already a native Shizu module (idempotent skip)."""
    try:
        tree = ast.parse(source.encode("utf-8"))
    except SyntaxError:
        return False
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "shizu":
            if any(alias.name in ("loader", "utils") for alias in node.names):
                return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.posonlyargs + node.args.args]
            if args[:3] == ["self", "app", "message"]:
                return True
    return False


def _detect_engine(tree: ast.Module, source: str) -> str:
    """Pick the target engine from imports and call patterns (Mode A vs B)."""
    telethon_markers = (
        "telethon.tl",
        "heroku.tl",
        "heroku_new.tl",
        "telethon.errors",
        "heroku.errors",
        "herokutl",
        "hikkatl",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if any(node.module.startswith(m) for m in telethon_markers):
                return ENGINE_TELETHON
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if any(alias.name.startswith(m) for m in telethon_markers):
                    return ENGINE_TELETHON
        elif isinstance(node, ast.Attribute):
            # ``events.*`` / ``client(...)`` raw TL usage.
            if isinstance(node.value, ast.Name) and node.value.id == "events":
                return ENGINE_TELETHON
    if re.search(r"(?m)^\s*(?:from|import)\s+telethon\b", source):
        return ENGINE_TELETHON
    return ENGINE_PYROGRAM


class _Recombiner(ast.NodeTransformer):
    """Rewrite a Heroku/Hikka module AST into a native Shizu module AST."""

    def __init__(self, engine: str, name: str, author: str):
        self.engine = engine
        self.module_name = name
        self.author = author
        self.replacements: list[str] = []
        self._needs_pyrogram_import = False
        self._needs_utils_import = False
        self._needs_inline_edit_import = False
        self._needs_dialog_filter = False
        self._utils_imported = False
        self._form_vars: set[str] = set()
        self._in_init = False

    # -- helpers ---------------------------------------------------------
    def _record(self, text: str):
        if text not in self.replacements:
            self.replacements.append(text)

    def _is_message(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and node.id == "message"

    @staticmethod
    def _collect_form_vars(func_node) -> set[str]:
        """Names that hold an inline form in a function.

        Includes parameters named ``form``/``form_uid`` (forms passed between
        functions) and names assigned from ``self.inline.form(...)``.
        """
        names: set[str] = set()
        args = getattr(func_node, "args", None)
        if args is not None:
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
                if arg.arg in ("form", "form_uid"):
                    names.add(arg.arg)
        for node in ast.walk(func_node):
            if not isinstance(node, ast.Assign):
                continue
            value = node.value
            if isinstance(value, ast.Await):
                value = value.value
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute)
                and value.func.attr == "form"
                and isinstance(value.func.value, ast.Attribute)
                and value.func.value.attr == "inline"
            ):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
        return names

    # -- imports ---------------------------------------------------------
    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.AST:
        target, level = _module_target(node.module, node.level)
        if target != node.module or level != node.level:
            node.module, node.level = target, level
            self._record(f"import {'.' * level}{target or ''}")
        if node.module == "shizu" and any(
            alias.name == "utils" for alias in node.names
        ):
            self._utils_imported = True
        return node

    def visit_Import(self, node: ast.Import) -> ast.AST:
        for alias in node.names:
            target, _ = _module_target(alias.name, 0)
            if target != alias.name:
                alias.name = target
                self._record(f"import {target}")
            if alias.name == "utils":
                self._utils_imported = True
        return node

    # -- classes & decorators -------------------------------------------
    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        has_module = False
        keep: list[ast.expr] = []
        for decorator in node.decorator_list:
            func = decorator.func if isinstance(decorator, ast.Call) else decorator
            attr = func.attr if isinstance(func, ast.Attribute) else None
            if attr == "tds":
                self._record("removed @loader.tds")
                continue
            if attr == "module":
                has_module = True
            keep.append(decorator)
        if not has_module:
            module_dec = (
                ast.parse(
                    f"@loader.module(name={self.module_name!r}, author={self.author!r})\n"
                    "class _P: pass",
                    mode="exec",
                )
                .body[0]
                .decorator_list[0]
            )
            keep.insert(0, module_dec)
            self._record("added @loader.module")
        node.decorator_list = keep
        self.generic_visit(node)
        return node

    # -- methods ---------------------------------------------------------
    def _rebuild_args(self, node, *, add_app: bool):
        args = node.args
        if add_app and "app" not in [a.arg for a in args.args]:
            app_arg = ast.arg(
                arg="app", annotation=ast.Name(id="Client", ctx=ast.Load())
            )
            message_ann = ast.Name(id="types.Message", ctx=ast.Load())
            new_args = [a for a in args.args if a.arg != "message"]
            new_args.append(app_arg)
            message_arg = ast.arg(arg="message", annotation=message_ann)
            new_args.append(message_arg)
            args.args = new_args
            self._needs_pyrogram_import = True
            self._record("command/watcher signature -> (self, app, message)")

    @staticmethod
    def _decorator_attr(decorator: ast.AST) -> str | None:
        func = decorator.func if isinstance(decorator, ast.Call) else decorator
        return func.attr if isinstance(func, ast.Attribute) else None

    def _visit_function(self, node):
        decorator_attrs = {self._decorator_attr(d) for d in node.decorator_list}
        has_command_dec = "command" in decorator_attrs
        has_watcher_dec = "watcher" in decorator_attrs
        is_command = node.name.endswith("cmd") or has_command_dec
        is_watcher = node.name == "watcher" or has_watcher_dec
        already_decorated = has_command_dec or has_watcher_dec
        if self.engine == ENGINE_PYROGRAM and (is_command or is_watcher):
            if is_command and not already_decorated:
                node.decorator_list.insert(
                    0,
                    ast.parse("@loader.command()\ndef _c(): pass", mode="exec")
                    .body[0]
                    .decorator_list[0],
                )
                self._record("added @loader.command()")
            self._rebuild_args(node, add_app=True)
        # Track form variables for this function so ``form.edit(...)`` can be
        # rewritten to Shizu's ``edit(form_uid=form, ...)`` helper.
        outer_forms = self._form_vars
        self._form_vars = outer_forms | self._collect_form_vars(node)
        self.generic_visit(node)
        self._form_vars = outer_forms
        return node

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    # -- call rewrites ---------------------------------------------------
    def visit_Call(self, node: ast.Call) -> ast.AST:
        func = node.func
        # iter_dialogs(...) -> _shizu_skip_login_dialogs(iter_dialogs(...))
        # Keeps the login-code service chat (777000) out of the result so BeSafe
        # does not block third-party dialog iteration.
        if isinstance(func, ast.Attribute) and func.attr == "iter_dialogs":
            self.generic_visit(node)
            wrapper = ast.Call(
                func=ast.Name(id="_shizu_skip_login_dialogs", ctx=ast.Load()),
                args=[node],
                keywords=[],
            )
            self._needs_dialog_filter = True
            self._record("iter_dialogs(...) -> filtered (skip login chat 777000)")
            return ast.copy_location(wrapper, node)
        # form.edit(...) -> edit(form_uid=form, ...)  [Shizu inline helper]
        # Shizu's inline.form() returns a uid string, not an object with .edit().
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "edit"
            and isinstance(func.value, ast.Name)
            and func.value.id in self._form_vars
        ):
            self.generic_visit(node)
            node.func = ast.Name(id="edit", ctx=ast.Load())
            node.keywords.insert(
                0,
                ast.keyword(
                    arg="form_uid",
                    value=ast.Name(id=func.value.id, ctx=ast.Load()),
                ),
            )
            self._needs_inline_edit_import = True
            self._record("form.edit(...) -> edit(form_uid=form, ...)")
            return node
        # self.strings(key, message, ...) -> self.strings(key)
        # Shizu's Strings.__call__ takes only the key; Heroku passes a message
        # for language selection, which Shizu does not accept.
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "strings"
            and isinstance(func.value, ast.Name)
            and func.value.id == "self"
            and len(node.args) > 1
        ):
            node.args = node.args[:1]
            self._record("self.strings(key, message) -> self.strings(key)")
            self.generic_visit(node)
            return node
        # utils.answer(message, ...) -> message.answer(...)  [Pyrogram only]
        if (
            self.engine == ENGINE_PYROGRAM
            and isinstance(func, ast.Attribute)
            and func.attr == "answer"
            and isinstance(func.value, ast.Name)
            and func.value.id == "utils"
            and node.args
            and self._is_message(node.args[0])
        ):
            self.generic_visit(node)
            node.func = ast.Attribute(value=node.args[0], attr="answer", ctx=ast.Load())
            node.args = node.args[1:]
            self._record("utils.answer(message, ...) -> message.answer(...)")
            return node
        # utils.get_args_raw(message) / utils.get_args(message)  [Pyrogram only]
        if (
            self.engine == ENGINE_PYROGRAM
            and isinstance(func, ast.Attribute)
            and func.attr in ("get_args_raw", "get_args")
            and isinstance(func.value, ast.Name)
            and func.value.id == "utils"
            and node.args
            and self._is_message(node.args[0])
        ):
            attr = func.attr
            self.generic_visit(node)
            node.func = ast.Attribute(value=node.args[0], attr=attr, ctx=ast.Load())
            node.args = []
            self._record(f"utils.{attr}(message) -> message.{attr}()")
            return node
        # Mode B (Telethon): message.get_args_raw()/get_args() are Pyrogram-only
        # helpers; route them through utils, which handle Telethon messages.
        if (
            self.engine == ENGINE_TELETHON
            and isinstance(func, ast.Attribute)
            and func.attr in ("get_args_raw", "get_args")
            and self._is_message(func.value)
        ):
            attr = func.attr
            self.generic_visit(node)
            node.func = ast.Attribute(
                value=ast.Name(id="utils", ctx=ast.Load()),
                attr=attr,
                ctx=ast.Load(),
            )
            node.args = [func.value]
            self._needs_utils_import = True
            self._record(f"message.{attr}() -> utils.{attr}(message)")
            return node
        self.generic_visit(node)
        return node

    # -- await getter -> property (Pyrogram only) -----------------------
    def visit_Await(self, node: ast.Await) -> ast.AST:
        value = node.value
        if (
            self.engine == ENGINE_PYROGRAM
            and isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and self._is_message(value.func.value)
        ):
            mapping = {
                "get_reply_message": "reply_to_message",
                "get_sender": "from_user",
                "get_chat": "chat",
            }
            attr = value.func.attr
            if attr in mapping:
                self._record(f"await message.{attr}() -> message.{mapping[attr]}")
                return ast.copy_location(
                    ast.Attribute(
                        value=value.func.value,
                        attr=mapping[attr],
                        ctx=ast.Load(),
                    ),
                    node,
                )
        self.generic_visit(node)
        return node

    # -- message.raw_text ----------------------------------------------
    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if (
            self.engine == ENGINE_PYROGRAM
            and node.attr == "raw_text"
            and self._is_message(node.value)
        ):
            self._record("message.raw_text -> (message.text or message.caption or '')")
            return ast.copy_location(
                ast.parse('(message.text or message.caption or "")', mode="eval").body,
                node,
            )
        self.generic_visit(node)
        return node


def _wrap_strings_in_init(tree: ast.Module) -> bool:
    """Wrap bare ``self.strings(...)`` calls inside ``__init__`` in a lambda.

    A parent map is built first so a call can be told apart from one that is
    already the body of a lambda (those are left untouched).
    """
    changed = False
    parents: dict[ast.AST, ast.AST] = {}

    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    for node in list(ast.walk(tree)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "strings"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "self"
        ):
            continue
        # Find enclosing __init__.
        cursor = parents.get(node)
        in_init = False
        in_lambda = False
        while cursor is not None:
            if isinstance(cursor, ast.Lambda):
                in_lambda = True
                break
            if isinstance(cursor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                in_init = cursor.name == "__init__"
                break
            cursor = parents.get(cursor)
        if in_init and not in_lambda:
            parent = parents.get(node)
            if isinstance(parent, ast.Assign):
                continue
            new_lambda = ast.parse("lambda: None", mode="eval").body
            new_lambda.body = node
            _replace_child(parent, node, new_lambda)
            changed = True
    return changed


def _replace_child(parent: ast.AST, old: ast.AST, new: ast.AST):
    for child_name, value in ast.iter_fields(parent):
        if value is old:
            setattr(parent, child_name, new)
            return
        if isinstance(value, list):
            for index, item in enumerate(value):
                if item is old:
                    value[index] = new
                    return


def _adapt_validators(tree: ast.Module) -> list[str]:
    """Downgrade unsupported Heroku validators inside ``ConfigValue`` to safe ones."""
    downgraded: list[str] = []

    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "ConfigValue"
        ):
            continue
        for keyword in node.keywords:
            if keyword.arg != "validator":
                continue
            value = keyword.value
            if isinstance(value, ast.Call):
                func = value.func
                name = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id
                    if isinstance(func, ast.Name)
                    else ""
                )
                if name not in _SAFE_VALIDATORS:
                    downgraded.append(name or "validator")
                    keyword.value = ast.parse(
                        "loader.validators.String()", mode="eval"
                    ).body
    return downgraded


def _extract_meta(source: str) -> tuple[list[str], str]:
    """Return kept meta comment lines and the source with dropped scope tags."""
    kept: list[str] = []
    cleaned_lines: list[str] = []
    for line in source.splitlines():
        if _SCOPE_DROP_RE.match(line):
            continue
        if _META_KEEP_RE.match(line):
            kept.append(line.strip())
        cleaned_lines.append(line)
    return kept, "\n".join(cleaned_lines)


def _header(engine: str, replacements: list[str], meta: list[str]) -> str:
    lines = [
        f"# 🔄 Recombined for Shizu ({ENGINE_LABELS.get(engine, engine)}) from a Heroku/Hikka source.",
        "# This file is a static AST recombination; the original is pinned for updates.",
    ]
    if replacements:
        lines.append("# Replacements:")
        lines.extend(f"#   - {item}" for item in replacements)
    lines.extend(meta)
    lines.append("")
    return "\n".join(lines)


def transpile(source: str) -> TranspileResult:
    """Recombine ``source`` into a native Shizu module.

    Returns a :class:`TranspileResult`. When the source is already native
    (``ported`` is ``False``) the original source is returned unchanged.
    """
    if is_shizu_native(source):
        return TranspileResult(source, ENGINE_PYROGRAM, False, [], source)

    meta, cleaned = _extract_meta(source)
    tree = ast.parse(cleaned.encode("utf-8"))
    engine = _detect_engine(tree, cleaned)

    name_match = _NAME_RE.search(cleaned)
    author_match = _AUTHOR_RE.search(cleaned)
    module_name = name_match.group(1) if name_match else "Module"
    author = author_match.group(1) if author_match else "heroku"

    recombiner = _Recombiner(engine, module_name, author)
    tree = recombiner.visit(tree)
    ast.fix_missing_locations(tree)

    if recombiner._needs_pyrogram_import:
        _inject_pyrogram_import(tree)
    if recombiner._needs_utils_import and not recombiner._utils_imported:
        _inject_utils_import(tree)
    if recombiner._needs_inline_edit_import:
        _inject_inline_edit_import(tree)
    if recombiner._needs_dialog_filter:
        _inject_dialog_filter(tree)

    _wrap_strings_in_init(tree)
    downgraded = _adapt_validators(tree)
    if downgraded:
        recombiner.replacements.append(
            "validators -> safe defaults: " + ", ".join(sorted(set(downgraded)))
        )
    ast.fix_missing_locations(tree)

    body = ast.unparse(tree)
    header = _header(engine, recombiner.replacements, meta)
    final = header + body + "\n"

    # The recombined source must itself parse.
    ast.parse(final.encode("utf-8"))

    return TranspileResult(final, engine, True, recombiner.replacements, source)


def _inject_pyrogram_import(tree: ast.Module):
    """Insert ``from pyrogram import Client, types`` after the module docstring."""
    import_node = ast.parse("from pyrogram import Client, types", mode="exec").body[0]
    index = 0
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        index = 1
    tree.body.insert(index, import_node)


def _inject_utils_import(tree: ast.Module):
    """Insert ``from shizu import utils`` after the module docstring."""
    import_node = ast.parse("from shizu import utils", mode="exec").body[0]
    index = 0
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        index = 1
    tree.body.insert(index, import_node)


def _inject_inline_edit_import(tree: ast.Module):
    """Insert ``from shizu.bot.events import edit`` after the module docstring."""
    import_node = ast.parse("from shizu.bot.events import edit", mode="exec").body[0]
    index = 0
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        index = 1
    tree.body.insert(index, import_node)


def _inject_dialog_filter(tree: ast.Module):
    """Insert an async generator that skips the login-code chat (777000)."""
    helper = (
        "async def _shizu_skip_login_dialogs(iterable):\n"
        "    async for item in iterable:\n"
        "        if getattr(item, 'id', None) == 777000:\n"
        "            continue\n"
        "        yield item\n"
    )
    node = ast.parse(helper, mode="exec").body[0]
    index = 0
    if (
        tree.body
        and isinstance(tree.body[0], ast.Expr)
        and isinstance(tree.body[0].value, ast.Constant)
        and isinstance(tree.body[0].value.value, str)
    ):
        index = 1
    tree.body.insert(index, node)
