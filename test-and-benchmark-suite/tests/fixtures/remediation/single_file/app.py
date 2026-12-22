"""Small single-file fixture used by determinism and golden gates."""


def helper(value: int) -> int:
    return value + 1


class Service:
    def run(self, value: int) -> int:
        return helper(value)


def invoke():
    return external_tool.missing_call()
