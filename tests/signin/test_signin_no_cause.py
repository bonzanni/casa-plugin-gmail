"""No library error carries another exception with it.

Where the library turns a failure into one of its own errors, that error is
raised `from None`: it has no cause, and its context is suppressed. What a
dependency raised can hold what the request carried and what the answer
returned (google-auth's refresh error keeps the token endpoint's answer, the
tokens in it included), and a rendered traceback prints a cause, and a
context that is not suppressed, with everything they say. What the library
wants to keep of a failure it puts into its own error's text.

The check is on the source, for every module of the package outside
`testing/`: a `raise` that names a cause names `None`, and a `raise` of a new
exception inside an `except` block does so too (there the failure being
handled would travel as the context).
"""
import ast


def _modules(package):
    for path in sorted(package.rglob("*.py")):
        rel = path.relative_to(package)
        if rel.parts[0] == "testing" or "__pycache__" in rel.parts:
            continue
        yield rel, path


def _chained_raises(source: str) -> list[int]:
    """The lines of every `raise` in `source` that lets another exception
    travel with the one it raises."""
    found = []

    class Walk(ast.NodeVisitor):
        handlers = 0

        def visit_ExceptHandler(self, node):
            self.handlers += 1
            self.generic_visit(node)
            self.handlers -= 1

        def visit_FunctionDef(self, node):
            # A function defined inside a handler runs later, outside it.
            outer, self.handlers = self.handlers, 0
            self.generic_visit(node)
            self.handlers = outer
        visit_AsyncFunctionDef = visit_Lambda = visit_FunctionDef

        def visit_Raise(self, node):
            from_none = isinstance(node.cause, ast.Constant) and node.cause.value is None
            if node.exc is not None and not from_none and (node.cause is not None
                                                           or self.handlers):
                found.append(node.lineno)
            self.generic_visit(node)
    Walk().visit(ast.parse(source))
    return found


def test_no_library_module_raises_an_error_that_carries_another(signin_home):
    modules = list(_modules(signin_home.package))
    assert modules, "no library module found"
    found = [f"{rel}:{line}" for rel, path in modules
             for line in _chained_raises(path.read_text(encoding="utf-8"))]
    assert found == []


def test_the_check_finds_a_cause_and_a_context_and_nothing_else():
    chained = """
def a():
    try:
        work()
    except OSError as exc:
        raise Mine("x") from exc

def b():
    failure = None
    try:
        work()
    except OSError as exc:
        failure = exc
    raise Mine("x") from failure

def c():
    try:
        work()
    except OSError:
        raise Mine("x")

def d():
    try:
        work()
    except OSError:
        if again():
            raise Mine("x")
"""
    assert _chained_raises(chained) == [6, 14, 20, 27]
    alone = """
def a():
    try:
        work()
    except OSError as exc:
        raise Mine(str(exc)) from None

def b():
    try:
        work()
    except OSError:
        raise

def c():
    raise Mine("x")

def d():
    try:
        work()
    except OSError:
        def later():
            raise Mine("x")
        return later

def e():
    try:
        work()
    except Mine:
        raise
    except Exception as exc:
        failed = type(exc).__name__
    raise Mine(failed)
"""
    assert _chained_raises(alone) == []
