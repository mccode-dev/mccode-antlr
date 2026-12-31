from textwrap import dedent
from mccode_antlr.loader import parse_mcstas_instr
from mccode_antlr.test import gpu_compiled_test
from mccode_antlr.utils import compile_and_run
from mccode_antlr.reader.registry import InMemoryRegistry


# config['flags']['acc'] = "-lm -fast -Minfo=accel -acc=host -DOPENACC -x c -D_POSIX_C_SOURCE=2"


class Capturing(list):
    def __enter__(self):
        from io import StringIO
        import sys
        self._stdout = sys.stdout
        sys.stdout = self._stringio = StringIO()
        return self

    def __exit__(self, *args):
        import sys
        self.extend(self._stringio.getvalue().splitlines())
        del self._stringio  # free up some memory
        sys.stdout = self._stdout


def instrument_translation_prints_funnel(instr):
    import re
    from mccode_antlr.compiler.c import instrument_source
    from mccode_antlr import Flavor
    # Check that the McStas-parsing of the instrument prints '-DFUNNEL' to STDOUT
    with Capturing() as output:
        instrument_source(instr, Flavor.MCSTAS, {}, False)

    flags_line = re.compile('^CFLAGS=.*$')

    return any('-DFUNNEL' in line for line in output if flags_line.match(line))


FAKE_COMPONENTS = dict(
    with_noacc=dedent("""DEFINE COMPONENT with_noacc
    SETTING PARAMETERS (int n)
    NOACC
    TRACE
    %{
      for (int i= 0; i < n; i++) {
        printf("%d\\n", i);
      }
    %}
    END
    """),
    without_noacc=dedent("""DEFINE COMPONENT without_noacc
    SETTING PARAMETERS (int n)
    TRACE
    %{
      double store = 3.14159;
      for (int i = 0; i < n; i++) {
        store /= 2.0;
      }
    %}
    END
    """),
)


in_memory = InMemoryRegistry("test_components")
for comp, repr in FAKE_COMPONENTS.items():
    in_memory.add_comp(comp, repr)


@gpu_compiled_test
def test_simple_acc():
    instr = parse_mcstas_instr(dedent("""
    define instrument test_simple_acc(dummy=0.)
    trace
    component origin = without_noacc() at (0, 0, 0) absolute
    end
    """), registries=[in_memory])
    assert not instrument_translation_prints_funnel(instr)
    compile_and_run(instr, '-n 1 dummy=2', target={'acc': True})


@gpu_compiled_test
def test_cpu_only_instance():
    instr = parse_mcstas_instr(dedent("""
    define instrument test_cpu_only_instance(dummy=0.)
    trace
    component origin = without_noacc() at (0, 0, 0) absolute
    cpu component ordered = without_noacc() at (0, 0, 1) absolute
    component disordered = without_noacc() at (0, 0, 2) absolute
    end
    """), registries=[in_memory])
    assert instrument_translation_prints_funnel(instr)
    compile_and_run(instr, '-n 1 dummy=2', target={'acc': True})



@gpu_compiled_test
def test_noacc_component():
    instr = parse_mcstas_instr(dedent("""
    define instrument test_noacc_instance(dummy=0.)
    trace
    component origin = without_noacc() at (0, 0, 0) absolute
    component ordered = with_noacc() at (0, 0, 1) absolute
    end
    """), registries=[in_memory])
    assert instrument_translation_prints_funnel(instr)
    compile_and_run(instr, '-n 1 dummy=2', target={'acc': True})


@gpu_compiled_test
def test_cpu_and_noacc_component():
    instr = parse_mcstas_instr(dedent("""
    define instrument test_cpu_and_noacc_component(dummy=0.)
    trace
    component origin = without_noacc() at (0, 0, 0) absolute
    cpu component ordered = with_noacc() at (0, 0, 1) absolute
    end
    """), registries=[in_memory])
    assert instrument_translation_prints_funnel(instr)
    compile_and_run(instr, '-n 1 dummy=2', target={'acc': True})




def test_ray_loops_handle_large_ncount():
    # McCode#3230: a 32-bit loop index (MSVC long) wrapped for ncount >= 2^32,
    # and the funnel must fail cleanly when it cannot allocate its batch
    from mccode_antlr.compiler.c import instrument_source
    from mccode_antlr import Flavor
    instr = parse_mcstas_instr(dedent("""
    define instrument test_ray_loops_handle_large_ncount(dummy=0.)
    trace
    component origin = without_noacc() at (0, 0, 0) absolute
    end
    """), registries=[in_memory])
    source = instrument_source(instr, Flavor.MCSTAS, {}, False)
    assert 'for (unsigned long long pidx=0 ; pidx < gpu_innerloop ; pidx++)' in source
    assert 'if (!particles || !pbuffer)' in source


def test_funnel_exact_split(monkeypatch):
    # McCode#3349: exact SPLIT N via funnel_compact/funnel_split_expand, for runtimes that have them
    import mccode_antlr.translators.c_raytrace as cr
    from mccode_antlr.compiler.c import instrument_source
    from mccode_antlr import Flavor
    monkeypatch.setattr(cr, 'FUNNEL_EXACT_SPLIT', '0')
    instr = parse_mcstas_instr(dedent("""
    define instrument test_funnel_exact_split(dummy=0.)
    uservars %{ int copies; %}
    trace
    component origin = without_noacc() at (0, 0, 0) absolute
    split copies component second = without_noacc() at (0, 0, 1) absolute
    end
    """), registries=[in_memory])
    source = instrument_source(instr, Flavor.MCSTAS, {}, False)
    funnel = source[source.index('void raytrace_all_funnel'):source.index('} /* raytrace_all_funnel */')]
    assert 'sort_absorb_last' not in funnel and 'pbuffer' not in funnel
    assert 'funnel_compact(particles, split_save_second, livebatchsize, gpu_innerloop, &SplitS_second)' in funnel
    # evaluated for each ray, inside the kernel before the SPLIT
    assert '_particle->_split = copies;\n      particles[pidx] = _particle_local;' in funnel
    assert 'free(split_save_second);' in funnel
    assert funnel.count('{') == funnel.count('}') + 1  # the function's own closing brace is cut off


def test_funnel_group():
    # McCode#3349: rays that skip a GROUP member still need its coordinate transform,
    # not SCATTERED rays are restored, and SCATTERED rays also skip the last member
    from mccode_antlr.compiler.c import instrument_source
    from mccode_antlr import Flavor
    instr = parse_mcstas_instr(dedent("""
    define instrument test_funnel_group(dummy=0.)
    trace
    component origin = without_noacc() at (0, 0, 0) absolute
    component first = without_noacc() at (0, 0, 1) absolute group g
    component last = without_noacc() at (0, 0, 2) absolute group g
    end
    """), registries=[in_memory])
    source = instrument_source(instr, Flavor.MCSTAS, {}, False)
    funnel = source[source.index('void raytrace_all_funnel'):source.index('} /* raytrace_all_funnel */')]
    last = funnel[funnel.index('// last'):]
    assert last.index('mccoordschange(_last_var') < last.index('_particle->_index == 3')
    assert 'if (SCATTERED) _particle->_index = 3;' in funnel
    assert funnel.count('else particle_restore(_particle, &_particle_save); // not SCATTERED in GROUP') == 1


def test_funnel_when_string_functions():
    # WHEN expressions run on the GPU in FUNNEL, where strcmp and strlen do not exist
    from mccode_antlr.compiler.c import instrument_source
    from mccode_antlr import Flavor
    instr = parse_mcstas_instr(dedent("""
    define instrument test_funnel_when(string s="0")
    trace
    component origin = without_noacc() at (0, 0, 0) absolute
    component second = without_noacc() when (strlen(s) && strcmp(s, "0")) at (0, 0, 1) absolute
    end
    """), registries=[in_memory])
    source = instrument_source(instr, Flavor.MCSTAS, {}, False)
    funnel = source[source.index('void raytrace_all_funnel'):source.index('} /* raytrace_all_funnel */')]
    when = funnel.index('// conditional WHEN')
    for name, define in (('strcmp', '#define strcmp(a,b) str_comp(a,b)'), ('strlen', '#define strlen(a) str_len(a)')):
        assert funnel.rindex(f'#undef {name}', 0, when) < funnel.index(define) < when


def test_funnel_jump():
    # As in raytrace(): counters start at 0, JUMP back loops inside the kernel, but not over a SPLIT
    from mccode_antlr.compiler.c import instrument_source
    from mccode_antlr import Flavor

    def funnel(split):
        instr = parse_mcstas_instr(dedent(f"""
        define instrument test_funnel_jump(dummy=0.)
        trace
        component origin = without_noacc() at (0, 0, 0) absolute
        component first = without_noacc() at (0, 0, 1) absolute
        {split} component last = without_noacc() at (0, 0, 2) absolute jump first iterate 3
        end
        """), registries=[in_memory])
        source = instrument_source(instr, Flavor.MCSTAS, {}, False)
        return source[source.index('void raytrace_all_funnel'):source.index('} /* raytrace_all_funnel */')]

    code = funnel('')
    steps = ['_logic.Jump_last_first=0;', 'flag_nocoordschange=0;', '// iterate components', '// origin', 'do { //', '// first',
             '// last', '++_particle->_logic.Jump_last_first < 3', '} while (!ABSORBED && _particle->_index <= 3);']
    positions = [code.index(step) for step in steps]
    assert positions == sorted(positions)
    assert '#error' not in code
    assert '#error JUMP back over a SPLIT' in funnel('split 2')
