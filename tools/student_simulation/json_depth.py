"""Check parsed JSON nesting without recursing or copying wide containers."""


def require_json_depth(value: object, limit: int) -> None:
    if not isinstance(value, (list, dict)):
        return
    stack = [iter(value.values() if isinstance(value, dict) else value)]
    while stack:
        try:
            child = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if isinstance(child, (list, dict)):
            if len(stack) >= limit:
                raise ValueError("JSON nesting exceeds recursion limit")
            stack.append(iter(child.values() if isinstance(child, dict) else child))
