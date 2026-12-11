"""--experimental: USERVARS initializers are applied to every new particle (not yet in upstream McCode)."""
from textwrap import dedent
from mccode_antlr.test import compiled_test

COMP = dedent("""\
    DEFINE COMPONENT Tallied
    SETTING PARAMETERS ()
    USERVARS %{
    double tally[2] = {0.5, 1.5};
    %}
    TRACE %{ %}
    END
    """)

# Without initializers, --experimental zeroes what is otherwise left uninitialized
ZERO_INSTR = dedent("""\
    DEFINE INSTRUMENT uservars_zero()
    USERVARS %{
    char label[3];
    char names[2][8];
    int counts[4];
    int * ptr;
    %}
    TRACE
    COMPONENT first = Arm() AT (0, 0, 0) ABSOLUTE EXTEND %{
      printf("label=%zu names=%zu counts=%d ptr=%d\\n", strlen(label), strlen(names[1]),
             counts[0] + counts[3], ptr == NULL);
      strcpy(label, "ab"); strcpy(names[1], "abcdefg"); counts[0] = counts[3] = 5; ptr = &(counts[1]);
    %}
    END
    """)

# Each ray prints its starting values, then changes them: per-particle initialization
# means every ray prints the same line.
INSTR = dedent("""\
    DEFINE INSTRUMENT uservars_init()
    USERVARS %{
    double scale = 2.5;
    int lut[] = {1, 2, 3, 4};
    double m[2][3] = {{1, 2, 3}, {4, 5, 6}};
    int zeros[3] = {0};
    %}
    TRACE
    COMPONENT first = Tallied() AT (0, 0, 0) ABSOLUTE EXTEND %{
      printf("scale=%g lut=%d,%d m=%g,%g zeros=%d tally=%g\\n", scale, lut[0], lut[3],
             m[0][1], m[1][2], zeros[2], tally_1[0] + tally_1[1]);
      scale = -1; lut[0] = lut[3] = -1; m[0][1] = m[1][2] = -1; zeros[2] = -1; tally_1[0] = -1;
    %}
    END
    """)


def _parse(instr=INSTR):
    from mccode_antlr.loader import parse_mcstas_instr
    from mccode_antlr.reader.registry import InMemoryRegistry
    registry = InMemoryRegistry('test_experimental_uservars_init')
    registry.add_comp('Tallied', COMP)
    return parse_mcstas_instr(instr, registries=[registry])


def _translate(instr=INSTR, **config):
    from mccode_antlr import Flavor
    from mccode_antlr.translators.c import CTargetVisitor
    config.update(default_main=True, enable_trace=False, portable=False,
                  include_runtime=False, embed_instrument_file=False, verbose=False)
    return CTargetVisitor(_parse(instr), flavor=Flavor.MCSTAS, config=config).contents()


def _uservar_init(contents):
    start = contents.index('void particle_uservar_init(')
    return contents[start:contents.index('\n    }\n', start)]


def test_array_initializers_need_experimental():
    assert 'memcpy' not in _uservar_init(_translate())
    assert 'memcpy(p->lut' in _uservar_init(_translate(experimental=True))


@compiled_test
def test_experimental_initializers_apply_to_every_particle():
    from mccode_antlr.utils import compile_and_run
    results, _ = compile_and_run(_parse(), '-n 3', config={'experimental': True})
    lines = [x for x in results.decode('utf-8').splitlines() if x.startswith('scale=')]
    assert lines == ['scale=2.5 lut=1,4 m=2,6 zeros=0 tally=2'] * 3


def test_zeroing_needs_experimental():
    assert 'memset' not in _uservar_init(_translate(ZERO_INSTR))
    init = _uservar_init(_translate(ZERO_INSTR, experimental=True))
    for name in ('label', 'names', 'counts', 'ptr'):
        assert f'memset(&(p->{name}), 0, sizeof(p->{name}));' in init


@compiled_test
def test_experimental_zeroes_every_particle():
    from mccode_antlr.utils import compile_and_run
    results, _ = compile_and_run(_parse(ZERO_INSTR), '-n 3', config={'experimental': True})
    lines = [x for x in results.decode('utf-8').splitlines() if x.startswith('label=')]
    assert lines == ['label=0 names=0 counts=0 ptr=1'] * 3
