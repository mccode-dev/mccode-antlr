"""particle_uservar_id and particle_uservar_ptr number the uservars the same way (McCode #3257)."""
import re
from textwrap import dedent

from mccode_antlr.loader import parse_mcstas_instr
from mccode_antlr.reader.registry import InMemoryRegistry

TAGGER = dedent(r"""DEFINE COMPONENT Tagger
    USERVARS %{
    double tag;
    %}
    TRACE %{
    SCATTER;
    %}
    END
    """)


def _translate() -> str:
    from mccode_antlr import Flavor
    from mccode_antlr.translators.c import CTargetVisitor

    reg = InMemoryRegistry("uservar_id")
    reg.add_comp("Tagger", TAGGER)
    instr = parse_mcstas_instr(dedent("""DEFINE INSTRUMENT uservar_id_instr()
    USERVARS %{
    int flag;
    Rotation rot;
    %}
    TRACE
    COMPONENT a = Tagger() AT (0, 0, 0) ABSOLUTE
    COMPONENT b = Tagger() AT (0, 0, 1) ABSOLUTE
    END
    """), registries=[reg])
    config = dict(default_main=True, enable_trace=False, portable=True, include_runtime=False,
                  embed_instrument_file=False, verbose=False, output="uservar_id_instr.c")
    return CTargetVisitor(instr, flavor=Flavor.MCSTAS, config=config, verbose=False, debug=False).contents()


def test_id_and_pointer_agree():
    c_program = _translate()
    ptr = dict((n, int(i)) for i, n in re.findall(r'case (\d+): return \(void\*\)&\(p->(\w+)\);', c_program))
    ids = dict(re.findall(r'if \(!strcmp\(fullname, "(\w+)"\)\) return .*\? (\d+) : -1;', c_program))
    assert set(ptr) == {'flag', 'rot', 'tag_1', 'tag_2'}
    assert {n: int(i) for n, i in ids.items()} == ptr
    assert 'int particle_uservar_id(char *name, char *compname, size_t size)' in c_program
