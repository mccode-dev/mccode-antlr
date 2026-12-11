"""Issue #433: a fixed-size array USERVARS entry must keep its size in the particle struct."""
from textwrap import dedent
from mccode_antlr.test import compiled_test

INSTR = dedent("""\
    DEFINE INSTRUMENT uservars_array()
    USERVARS %{
    double hist[3];
    int counts[2][4];
    %}
    TRACE
    COMPONENT origin = Arm() AT (0, 0, 0) ABSOLUTE EXTEND %{
      hist[0] = 1; hist[1] = 2; hist[2] = 3;
      counts[1][3] = 7;
    %}
    COMPONENT report = Arm() AT (0, 0, 1) ABSOLUTE EXTEND %{
      printf("sum=%g last=%d\\n", hist[0] + hist[1] + hist[2], counts[1][3]);
    %}
    END
    """)

# Component USERVARS get one copy per instance, suffixed by the 1-based instance index
COMP = dedent("""\
    DEFINE COMPONENT Tallied
    SETTING PARAMETERS ()
    USERVARS %{
    double tally[3];
    %}
    TRACE %{ %}
    END
    """)

COMP_INSTR = dedent("""\
    DEFINE INSTRUMENT comp_uservars_array()
    TRACE
    COMPONENT first = Tallied() AT (0, 0, 0) ABSOLUTE EXTEND %{
      tally_1[0] = 1; tally_1[2] = 3;
    %}
    COMPONENT second = Tallied() AT (0, 0, 1) ABSOLUTE EXTEND %{
      tally_2[1] = 2;
      printf("first=%g second=%g\\n", tally_1[0] + tally_1[2], tally_2[1]);
    %}
    END
    """)


def _parse(contents):
    from mccode_antlr.loader import parse_mcstas_instr
    from mccode_antlr.reader.registry import InMemoryRegistry
    registry = InMemoryRegistry('test_uservars_array')
    registry.add_comp('Tallied', COMP)
    return parse_mcstas_instr(contents, registries=[registry])


def _translate(contents):
    from mccode_antlr import Flavor
    from mccode_antlr.translators.c import CTargetVisitor
    config = dict(default_main=True, enable_trace=False, portable=False,
                  include_runtime=False, embed_instrument_file=False, verbose=False)
    return CTargetVisitor(_parse(contents), flavor=Flavor.MCSTAS, config=config).contents()


def _run(contents):
    from mccode_antlr.utils import compile_and_run
    results, _ = compile_and_run(_parse(contents), "-n 1")
    return results.decode('utf-8').splitlines()


def test_array_uservars_declared_with_size():
    contents = _translate(INSTR)
    assert 'double hist[3];' in contents
    assert 'int counts[2][4];' in contents


def test_component_array_uservars_declared_with_size():
    contents = _translate(COMP_INSTR)
    assert 'double tally_1[3];' in contents
    assert 'double tally_2[3];' in contents


@compiled_test
def test_array_uservars_usable_at_runtime():
    assert 'sum=6 last=7' in _run(INSTR)


@compiled_test
def test_component_array_uservars_usable_at_runtime():
    assert 'first=4 second=2' in _run(COMP_INSTR)
