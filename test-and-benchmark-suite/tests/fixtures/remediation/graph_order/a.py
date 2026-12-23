"""ARCH-GRAPH-002 hash-seed determinism regression fixture.

Multiple files with distinct contextual stubs and external references so
stub-resolution order and external-symbol materialization are exercised under
different PYTHONHASHSEED values.
"""


def fa():
    return alpha.missing_one()


def fc():
    return delta.missing_four()


def fm():
    return beta.missing_two()
