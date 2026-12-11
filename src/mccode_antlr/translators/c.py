"""Translates a McComp instrument from its intermediate form to a C runtime source file."""
from dataclasses import dataclass
from .target import TargetVisitor, FileReplacement
from .c_listener import extract_c_declared_variables
from mccode_antlr import Flavor

import logging

logger = logging.getLogger(__name__)


def codegen_header_file_replacement(filename: str) -> FileReplacement | None:
    from re import compile, escape, MULTILINE
    from mccode_antlr.reader import codegen_registries
    reg = codegen_registries()[0]

    if not reg.known(filename):
        logger.info(f'Requested {filename=} is not known to the code generator registry')
        return

    replacement = reg.contents(filename)

    if filename.endswith('.h'):
        header_name = escape(filename[:-2]) + r'(?:\.h)?'
    else:
        header_name = escape(filename)

    pattern = compile(
        rf'^\s*#\s*include\s*(?:<\s*{header_name}\s*>|"\s*{header_name}\s*")\s*(?://.*|/\*.*\*/\s*)?$',
        flags=MULTILINE,
    )

    return FileReplacement(pattern, replacement)



def mccode_r_c_replacement() -> FileReplacement | None:
    """Some versions of the McCode libc file(s) on some systems need special content replacements"""
    # Notably, for Windows 
    # The included runtime implementation file 'mccode-r.c' under different McCode libc versions:
    #  - v3.6.9 to v3.7.5 includes a non-standard header "dirent.h", sourced from Conda Forge
    #  - v3.7.6 onward    includes a non-standard header "windirent.h", vendored for the code generator
    from platform import system
    from packaging.version import Version
    from mccode_antlr.reader.registry import mccode_registry_version
    if system() != 'Windows' or (version:=mccode_registry_version()) < Version('3.6.9'):
        return
    if version < Version('3.7.6'):
        logger.info('The McCode runtime expects your compiler to be able to find the "dirent.h" header file; you may need to install it from Conda Forge.')
        return
    return codegen_header_file_replacement('windirent.h')


@dataclass
class CInclude:
    parent: str
    name: str
    order: int
    content: str = ''

    def __hash__(self):
        return hash(self.parent + self.name + self.content)

    def __str__(self):
        return f'{self.parent}({self.order}):{self.name}'


def sort_include_hierarchy(includes: list[CInclude]):
    """Return a deduplicated, topologically sorted list of CInclude objects.

    CInclude(parent=P, name=N) means library N must be emitted before P uses it.
    Kahn's algorithm is used so the result is deterministic (tie-breaking by
    first-encounter order, which is Python 3.7+ dict insertion order).
    """
    if len(includes) == 0:
        return []
    # Build first-seen representative for each library name (deduplication).
    by_name: dict[str, CInclude] = {}
    for inc in includes:
        if inc.name not in by_name:
            by_name[inc.name] = inc
    # Build DAG: edge N -> P means "N must come before P".
    # Only add edges where both endpoints are library nodes.
    successors: dict[str, list[str]] = {n: [] for n in by_name}
    in_degree: dict[str, int] = {n: 0 for n in by_name}
    for inc in includes:
        if inc.parent in by_name and inc.name in by_name:
            successors[inc.name].append(inc.parent)
            in_degree[inc.parent] += 1
    # Kahn's algorithm: seed with zero-in-degree nodes in insertion order.
    queue = [n for n in by_name if in_degree[n] == 0]
    result: list[CInclude] = []
    while queue:
        node = queue.pop(0)
        result.append(by_name[node])
        for succ in successors[node]:
            in_degree[succ] -= 1
            if in_degree[succ] == 0:
                queue.append(succ)
    if len(result) != len(by_name):
        raise RuntimeError(f'Cycle detected in include hierarchy: {includes=}')
    return result


class CTargetVisitor(TargetVisitor, target_language='c'):
    def _file_contents(self, filename, preserve_escapes=False):
        lines = self.file_text(filename).split('\n')
        if lines and lines[-1] == '':
            lines.pop()
        if preserve_escapes:
            lines = [line.encode('unicode-escape').decode('utf-8') for line in lines]
        return '\n'.join(lines)

    def _handle_raw_c_include(self, parent: str, raw_c: str):
        import re
        from mccode_antlr.translators.includes import LIBRARY_INCLUDE_RE, FILE_INCLUDE_RE
        # Include statements without an extension are library includes (.h, plus .c if embedding the runtime)
        # McCode3 would insert the library immediately on first-encounter, but we want to collect all libraries
        # and ensure they're included before all components.

        # Get any library names in this block:
        libraries = list(dict.fromkeys([match.group('libname') for match in LIBRARY_INCLUDE_RE.finditer(raw_c)]))
        # *erase* the library includes from the block:
        raw_c = re.sub(LIBRARY_INCLUDE_RE, '', raw_c)

        # We must look through the to-be-included code *now* to see if it *also* includes more libraries.
        includes = [CInclude(parent=parent, name=lib, order=index, content=self._file_contents(f'{lib}.h'))
                    for index, lib in enumerate(libraries)]
        new_includes = []
        for include in includes:
            found_includes, include.content = self._handle_raw_c_include(include.name, include.content)
            if found_includes:
                new_includes.extend(found_includes)
                new_includes = list(dict.fromkeys(new_includes))
        if len(new_includes):
            includes.extend(new_includes)
            includes = list(dict.fromkeys(includes))

        # If there are any non-library includes remaining, we should insert them immediately:
        matches = list(FILE_INCLUDE_RE.finditer(raw_c))
        count = 0
        while len(matches):
            count += 1
            # matches[0] is a re.Match object with (start, stop) = matches[0].span(0) including the full matched string
            # We can use this directly to replace the match without using re.sub, which can cause problems if there are
            # escape characters in the replacement (It seems)
            start, stop = matches[0].span(0)
            raw_c = raw_c[:start] + self._file_contents(matches[0].group('filename')) + raw_c[stop:]

            #filename = matches[0].group('filename')
            #this_re = re.compile(rf'^\s*%include\s*"{filename}"\s*$', re.MULTILINE)
            #logger.info(f'Replacing {this_re} with file contents from {filename}')
            #raw_c = re.sub(this_re, self._file_contents(filename, True), raw_c)

            # re-match since we modified raw_c
            matches = list(FILE_INCLUDE_RE.finditer(raw_c))

        if count:
            found_includes, raw_c = self._handle_raw_c_include(parent, raw_c)
            if len(found_includes):
                includes.extend(found_includes)
                includes = list(dict.fromkeys(includes))

        return includes, raw_c

    def _parse_libraries_for_typedefs(self):
        from .c_listener import extract_c_defined_types as parse
        typedefs = set()
        for include in self.includes:
            # logger.debug(f'library {include.name}')
            # The files '%include'-d can themselves use the '%include' mechanism :/
            defined_types = parse(include.content, user_types=list(typedefs))
            typedefs = typedefs.union(set(defined_types))
            # logger.debug(f'{include.name} done')
        # types can also be defined in component 'SHARE' blocks:
        for block in [share for comp in self.source.component_types() if len(comp.share) for share in comp.share]:
            # TODO decide if this should be block.translated or block.source
            defined_types = parse(block.to_c(), user_types=list(typedefs))
            typedefs = typedefs.union(set(defined_types))
        self.typedefs = list(typedefs)

    def _determine_uservars(self):
        """An instrument can define 'USERVARS' which thus far has been treated as an unparsed block of code.
        We now must extract parameter declarations from this block (there should be *only* declarations, no
        initialization is supported in McCode-3).
        Each declaration *should* of the form
            {type} {name};
            {type} * {name};
            {type} {name}[N];
        Where {type} is a valid C typename _or_ a typename defined in any included libraries or 'SHARE' blocks.
        A possible future extension could allow for valid instantiation in the USERVAR blocks.
        This function extracts the parameter {name}, {type}, (scalar|pointer|array)-ness, and initializer if present
        for the unique set of all variables added to the _particle struct by the user -- it checks for name clashes
        between definitions as well (identical definitions are allowed but not equal named non-matching definitions)

        Extracted values are stored in namedtuple `CDeclaration` objects for easier interaction.
        """
        def extract_declares(name, raw_c_obj):
            # TODO decide if this should be raw_c_obj.translated or raw_c_obj.source
            c_decs = extract_c_declared_variables(raw_c_obj.to_c(), user_types=self.typedefs)
            # With 'experimental' the initializers are applied per particle (see header_pre_runtime)
            if not self.config.get('experimental') and any(d.init is not None for d in c_decs):
                logger.critical(f'Warning USERVARS block from {name} contains assignment(s) (= sign).')
                logger.critical('        Move them to an EXTEND section. May fail at compile')
            return c_decs

        declares = []  # runtime-accessing by 'ID' only possible if order is preserved
        for raw_user_vars_c_block in self.source.user:
            # declares = declares.union(extract_declares(self.source.name, raw_user_vars_c_block))
            declares.extend(extract_declares(self.source.name, raw_user_vars_c_block))
            declares = list(dict.fromkeys(declares))

        # Check for differing repeated declarations -- these are set elements with the same name:
        if len(set([d.name for d in declares])) != len(declares):
            raise RuntimeError(f"One or more instrument USERVARS repeated in {self.source.name}")

        # Look for USERVAR section(s) in the set of component definitions too:
        comp_declares = dict()
        for component in self.source.component_types():
            # temp_set = set()
            a_declares = []
            for raw_user_vars_c_block in component.user:
                # temp_set = temp_set.union(extract_declares(component.name, raw_user_vars_c_block))
                a_declares.extend(extract_declares(component.name, raw_user_vars_c_block))
                a_declares = list(dict.fromkeys(a_declares))
            comp_declares[component.name] = a_declares
            # Check for differing repeated declarations in this component:
            if len(set([d.name for d in comp_declares[component.name]])) != len(comp_declares[component.name]):
                raise RuntimeError(f"One or more component USERVARS repeated in {component.name}")

        # Go through all components with uservars, then through the instances of that type
        # and append the instance index to the name of the uservar
        inst_declares = dict()
        for comp_name, a_declares in comp_declares.items():
            i_declares = []
            for index, instance in enumerate(self.source.components):
                if instance.type.name == comp_name:
                    i_declares.extend([d.copy(suffix=str(index+1)) for d in a_declares])
            inst_declares[comp_name] = i_declares
        # Replace the component definition 'base' uservar declares with the 'real' ones:
        comp_declares = inst_declares

        # And between all components and the instrument
        nd = set([x for dec in comp_declares.values() for x in dec]).union(declares)
        if len(set([x.name for x in nd])) != len(nd):
            culprits = [x.name for x in self.source.component_types() if len(comp_declares[x.name])]
            raise RuntimeError(f'Conflicting USERVAR declarations between instrument {self.source.name} and {culprits}')

        self.instrument_uservars = declares
        self.component_uservars = comp_declares

    def _libc_registry(self):
        candidates = [reg for reg in self.source.registries if 'libc' == reg.name]
        return next(iter(candidates), None)

    def _libc_before(self, version: str) -> bool:
        from packaging.version import Version
        libc_registry = self._libc_registry()
        if libc_registry is None:
            return False
        return Version(libc_registry.version) < Version(version)

    def __post_init__(self):
        """Before doing *anything* else. We need to search through all raw C code for %include statements.
        This could not be done earlier if the goal is to have a clear separation between the parsing and target
        languages. (A different target language would not include the same libraries in its raw blocks)
        """
        # Make sure the registry list contains the C library registry, so that we can find and include files
        from ..reader.registry import ordered_registries, ensure_registries
        # make sure that the libc registry is present before sorting:
        self.source.registries = tuple(ordered_registries(ensure_registries(Flavor.BASE, list(self.source.registries))))

        # Check that the LIBC registry is not too old for current translation
        # NeXus interface changed in v3.5.20 release of McStas/McXtrace == McCode
        if self._libc_before('3.5.20'):
            logger.warning(f"Requested McCode libc version {self._libc_registry().version} may"
                            " cause errors since it is less than v3.5.20")

        includes = []
        inst = self.source
        for grp in (inst.user, inst.declare, inst.initialize, inst.save, inst.final):
            for block in grp:
                incs, block.translated = self._handle_raw_c_include(inst.name, block.source)
                includes.extend(incs)
                includes = list(dict.fromkeys(includes))
        for typ in inst.component_types():
            for grp in (typ.share, typ.user, typ.declare, typ.initialize, typ.trace, typ.save, typ.final, typ.display):
                for block in grp:
                    incs, block.translated = self._handle_raw_c_include(typ.name, block.source)
                    includes.extend(incs)
                    includes = list(dict.fromkeys(includes))
        for instance in inst.components:
            for block in instance.extend:
                incs, block.translated = self._handle_raw_c_include(instance.name, block.source)
                includes.extend(incs)
                includes = list(dict.fromkeys(includes))
        self.includes = sort_include_hierarchy(includes)

        # search the library headers for type definitions:
        self._parse_libraries_for_typedefs()

        # pull together the per-component-type defined parameters into a dictionary... since this is required
        # in multiple places :/  -- now using CDeclarator class objects
        for typ in inst.component_types():
            dp = []
            for block in typ.declare:
                # TODO decide if this should be block.translated or block.source
                dp.extend(extract_c_declared_variables(block.to_c(), user_types=self.typedefs))
                dp = list(dict.fromkeys(dp))
            self.component_declared_parameters[typ.name] = dp
        self._determine_uservars()

        # On specific OSs for specific McCode versions file(s) need special pattern(s) to be replaced:
        self.file_replacements = {'mccode-r.c': mccode_r_c_replacement()}

    def _instrument_and_component_uservars(self):
        uuv = [x for x in self.instrument_uservars]
        for comp_name, comp_uv in self.component_uservars.items():
            uuv.extend(comp_uv)
            uuv = list(dict.fromkeys(uuv))
        return uuv

    def visit_header(self):
        from mccode_antlr.config import config
        from .c_header import header_pre_runtime, header_post_runtime
        # Get the unique list of USERVAR declarations:
        # logger.debug(f'Instrument uservars = {self.instrument_uservars}')
        # uuv = set().union(self.instrument_uservars)
        # for x in self.component_uservars:
        #     uuv = uuv.union(x)

        uuv = self._instrument_and_component_uservars()
        self.out(header_pre_runtime(self.source, self.flavor, self.config, uuv))
        # runtime part
        name = str(self.flavor).lower()
        if self.config.get('include_runtime'):
            self.out('#define MC_EMBEDDED_RUNTIME')
            if self.known('mccode-r.h', strict=True):
                self.embed_file('mccode-r.h')
            else:
                self.configure_file('mccode-r.h.in', name)

            self.embed_file(f'{name}-r.h')
            self.embed_file("mccode-r.c")
            self.embed_file(f'{name}-r.c')
            if self.verbose:
                flags = config['flags']['nexus'].as_str_expanded()
                # libNeXus for runtimes before mccode-dev/McCode#2895, HDF5 after; see #405.
                # Match on the library name only (not e.g. '-lhdf5' or 'hdf5.lib') since the
                # linker-flag syntax differs per platform/compiler (gcc/clang vs MSVC).
                expect_hdf5 = not self._libc_before('3.10.1')
                library = 'hdf5' if expect_hdf5 else 'nexus'
                if library not in flags.lower():
                    required = 'HDF5' if expect_hdf5 else 'NeXus'
                    logger.warning(f"McCode library code changed after v3.10.0 to require linking against "
                                   f"{required}, but configured NeXus flags ('{flags}') do not mention it")
                logger.info(f"Compile with flags '{flags}' to enable NeXus support")
        else:
            # This only works if the module is *not* a compressed archive
            # If it is, we would need to do some trickery to ... write out the
            self.out(f'#include "{self.include_path("mccode-r.h")}"')
            path = self.include_path(f"{name}-r.h")
            self.out(f'#include "{path}"')
            libname = f'{name}-r.o'
            logger.debug(f"Dependency: mccode-r.o, {libname}")

        # # TODO insert includes here?
        # if len(self.includes):
        #     self.out("/* %include libraries from instrument and component definitions */")
        # for include in self.includes:
        #     self.out(f'/* Contents of {include.name}.h (requested from {include.parent})*/')
        #     self.out(include.content)

        self.out(header_post_runtime(self.source, self.flavor, self.config, self.include_path(),
                                     data_path=self._flavor_data_path()))
        if self.config.get('build_info', True):
            # Emitted separately rather than interpolated into header_post_runtime:
            # that function builds its output with textwrap.dedent, which takes the
            # common prefix over every line, so a multi-line unindented splice would
            # silently disable dedent for the whole block.
            from mccode_antlr.build_info import build_info_macros
            self.out(build_info_macros())

    def _flavor_data_path(self):
        """Return the comps root of the flavor-specific registry, or None.

        The generated C file uses ``#define MCSTAS <path>`` (or MCXTRACE) as the
        fallback search root for data files.  ``read_table-lib.c`` appends
        ``/data/<filename>`` to that path, so it must point at the comps directory
        (e.g. ``.cache/mccodeantlr/mcstas/vX.Y.Z/mcstas-comps``), not the libc root.
        """
        from pathlib import Path
        flavor_name = str(self.flavor).lower()
        if self.registries is None:
            return None
        for reg in self.registries:
            if reg.name != flavor_name:
                continue
            if reg.pooch is None:
                continue
            # pooch.path is the versioned cache directory, e.g.
            # ~/.cache/mccodeantlr/mcstas/v3.5.31 -- the comps sit one level below.
            comps_dir = Path(reg.pooch.path) / f'{flavor_name}-comps'
            if comps_dir.is_dir():
                return comps_dir
            # Fallback: return the pooch versioned path itself so at least
            # the version directory is on the search path.
            return Path(reg.pooch.path)
        return None

    def include_header(self, header: CInclude):
        self.info(f'include {header} header')
        self.out(f'/* Contents of {header.name}.h (requested from {header.parent}) */')
        self.out(header.content)

    def include_source(self, source: CInclude):
        self.info(f'include {source} source')
        # c files can %include *more* files! If the specified files have already been included, there's nothing
        # to do. Otherwise, panic.
        lib_names = [lib.name for lib in self.includes]
        c_name = f'{source.name}.c'
        c_libraries, c_content = self._handle_raw_c_include(c_name, self._file_contents(c_name))
        for c_lib in [c_lib for c_lib in c_libraries if c_lib.name not in lib_names]:
            logger.info(f'{c_name} requested {c_lib.name} but is has not been included yet!')
            self.include_header(c_lib)
            self.include_source(c_lib)
            #self.includes.append(c_lib)
        self.out(f'/* Contents of {source.name}.c (requested from {source.parent}) */')
        self.out(c_content)

    def visit_declare(self):
        from .c_decls import declarations_pre_libraries
        self.info("Writing instrument and components DECLARE")

        if len(self.includes):
            self.out("/* %include libraries from instrument and component definitions */")
        for include in self.includes:
            self.include_header(include)

        self.info('Pre library declarations')
        build_info_row = None
        if self.config.get('build_info', True):
            from mccode_antlr.build_info import build_info_c_row
            build_info_row = build_info_c_row(self.source, self.flavor, self.config)
        contents, warnings = declarations_pre_libraries(self.source, self.typedefs, self.component_declared_parameters,
                                                        line_directives=self.line_directives,
                                                        build_info_row=build_info_row)
        self.out(contents)

        self.info('Include runtime / list dependencies')
        if self.config.get('include_runtime'):
            for include in self.includes:
                self.include_source(include)
        else:
            for include in self.includes:
                logger.debug(f'Dependency: {include.name}.o')

        self.out("/* User declarations from instrument definition. Can define functions. */")
        self.out('\n'.join([dec.to_c(self.line_directives) for dec in self.source.declare]))
        # FIXME I _think_ these macro undefines are not used (that is, they're never defined in the first place)
        self.out('#undef compcurname\n#undef compcurtype\n#undef compcurindex')
        self.out(f"/* end of instrument '{self.source.name}' and components DECLARE */")

        self.warnings += warnings

    def visit_initialize(self):
        from .c_initialise import cogen_initialize
        self.out(cogen_initialize(self.source, self.component_declared_parameters, self.ok_to_skip,
                                  line_directives=self.line_directives,
                                  shorten=self.display_source_path))

    def enter_trace(self):
        from .c_trace import def_trace_section, cogen_trace_section
        self.out(def_trace_section(self.flavor))
        self.out(cogen_trace_section(self.flavor, self.source, self.component_declared_parameters,
                                     self.instrument_uservars, self.component_uservars,
                                     line_directives=self.line_directives,
                                     shorten=self.display_source_path))

    def leave_trace(self):
        from .c_trace import undef_trace_section
        self.out(undef_trace_section(self.flavor))

    def enter_uservars(self):
        # After cogen_trace_section, the USERVAR particle struct members need to be defined for raytrace
        uuv = self._instrument_and_component_uservars()
        self.out('\n'.join([f'#define {x.name} (_particle->{x.name})' for x in uuv]))

    def leave_uservars(self):
        # following TRACE before undef_trace_section, the USERVAR particle struct members need to be undef'd
        uuv = self._instrument_and_component_uservars()
        self.out('\n'.join([f'#undef {x.name}' for x in uuv]))

    def visit_raytrace(self):
        from .c_raytrace import cogen_raytrace
        self.out(cogen_raytrace(self.source, self.ok_to_skip))

    def visit_raytrace_funnel(self):
        from .c_raytrace import cogen_funnel
        self.out(cogen_funnel(self.source, self.ok_to_skip))

    def visit_save(self):
        from .c_save import cogen_save
        self.out(cogen_save(self.source, self.component_declared_parameters,
                            line_directives=self.line_directives,
                            shorten=self.display_source_path))

    def visit_finally(self):
        from .c_finally import cogen_finally
        self.out(cogen_finally(self.source, self.component_declared_parameters,
                               line_directives=self.line_directives,
                               shorten=self.display_source_path))

    def visit_display(self):
        from .c_display import cogen_display
        self.out(cogen_display(self.source, self.component_declared_parameters,
                               line_directives=self.line_directives,
                               shorten=self.display_source_path))

    def visit_macros(self):
        from .c_macros import cogen_getvarpars_fct, cogen_getcompindex_fct, cogen_getparticlevar_fct
        self.out(cogen_getvarpars_fct(self.source))
        self.out(cogen_getparticlevar_fct(self._instrument_and_component_uservars()))
        self.out(cogen_getcompindex_fct(self.source))
        self.embed_file('metadata-r.c')
        self.embed_file('mccode_main.c')
        self.out(f'/* end of generated C code for {self.source.name} */')

    def visit_flags(self):
        """Log the compilation flags; the generated header records them for mcrun as `* CFLAGS=`"""
        flags = self.source.decoded_flags()
        if len(flags):
            logger.debug(f'CFLAGS= {" ".join(flags)}')
