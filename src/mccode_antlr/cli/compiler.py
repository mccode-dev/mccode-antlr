"""Compile-only CLI entry points for McCode (McStas / McXtrace) instruments.

``mcc-antlr``  – compile for McStas
``mxc-antlr``  – compile for McXtrace

Accepts ``.instr``, ``.json`` (Instr objects), or pre-generated ``.c``
files and produces a compiled binary without running it.
"""
from __future__ import annotations


def compile_script_parser(prog: str):
    from argparse import ArgumentParser, BooleanOptionalAction
    from pathlib import Path
    from mccode_antlr import __version__

    def resolvable(name: str):
        return None if name is None else Path(name).resolve()

    parser = ArgumentParser(
        prog=prog,
        description=(
            f'Compile McCode instrument files to C binaries using {prog}.\n'
            'Accepts .instr, .json, or pre-generated .c files.'
        ),
    )
    aa = parser.add_argument

    aa('filename', type=resolvable, nargs=1, help='.instr / .json / .c file to compile')
    aa('-v', '--version', action='version', version=__version__)
    aa('-o', '--output', type=resolvable, default=None,
       help='Output path for the compiled binary (file or directory; defaults to CWD)')
    aa('-I', '--search-dir', action='append', type=resolvable, dest='search_dir',
       help='Extra component search directory (may be given more than once)')
    aa('-t', '--trace', action=BooleanOptionalAction, default=True,
       help="Enable 'trace' mode for instrument display (default: on)")
    aa('--source', action=BooleanOptionalAction, default=False,
       help='Embed the instrument source code in the executable')
    aa('--verbose', action=BooleanOptionalAction, default=False,
       help='Verbose compiler/linker output')
    aa('--experimental', action=BooleanOptionalAction, default=False,
       help='Enable translator features that are not (yet) in upstream McCode; the generated C then differs from what mcstas/mcxtrace produce')
    aa('--parallel', action='store_true', default=False,
       help='Use MPI multi-process parallelism')
    aa('--gpu', action='store_true', default=False,
       help='Use GPU OpenACC parallelism')
    aa('--nexus', action='store_true', default=False,
       help='Enable NeXus output support')
    aa('-c', '--dump-source', action='store_true', default=False, dest='dump_source',
       help='Keep the generated C source file alongside the binary')
    aa('--trust-local-registries', action=BooleanOptionalAction, default=None,
        help='Trust local registries from a serialized instrument')

    return parser


def mccode_compile_cmd(flavor, prog: str | None = None):
    """Entry point implementation shared by mcstas_compile and mcxtrace_compile."""
    import sys
    from pathlib import Path
    from os import R_OK, access
    from mccode_antlr import Flavor

    if prog is None:
        prog = str(flavor).lower() + 'c'
    args = compile_script_parser(prog).parse_args()
    from mccode_antlr.cli._common import configure_logging
    configure_logging(args.verbose)
    filename: Path = args.filename if isinstance(args.filename, Path) else next(iter(args.filename))
    if not isinstance(filename, Path):
        raise ValueError(f'{filename} should be a Path but is {type(filename)}')

    if not filename.exists() or not access(filename, R_OK):
        print(f'Error: {filename} does not exist or is not readable', file=sys.stderr)
        sys.exit(1)

    output: Path | None = args.output  # may be None, a file, or a directory

    target_kwargs = dict(
        mpi=args.parallel,
        acc=args.gpu,
        count=1,
        nexus=args.nexus,
    )

    suffix = filename.suffix.lower()

    if suffix == '.c':
        # Pre-generated C file – compile directly without reading an Instr object.
        from mccode_antlr.compiler.c import CBinaryTarget, compile_c_file

        target = CBinaryTarget(**target_kwargs)
        binary = compile_c_file(filename, target, output=output or Path(), replace=True)
        print(f'Compiled binary: {binary}')

    else:
        # .instr / .json – build an Instr object first, then compile.
        from mccode_antlr.cli.trust import apply_registry_trust
        from mccode_antlr.reader.registry import collect_local_registries
        from mccode_antlr.run.runner import mccode_compile

        apply_registry_trust(args)
        if suffix == '.json':
            from mccode_antlr.io.json import load_json
            from mccode_antlr.reader.registry import with_local_registries
            instrument = with_local_registries(load_json(filename), flavor, args.search_dir)
        else:
            from mccode_antlr.reader import Reader
            reader = Reader(registries=collect_local_registries(flavor, args.search_dir))
            instrument = reader.get_instrument(filename)

        # Determine binary destination -- a directory or nothing at all picks up
        # the target tag and platform extension; an explicit filename is honoured.
        from mccode_antlr.compiler.c import CBinaryTarget, binary_path as target_binary_path
        binary_path = target_binary_path(output, instrument.name,
                                         CBinaryTarget(**target_kwargs))

        config = dict(
            enable_trace=args.trace,
            embed_instrument_file=args.source,
            verbose=args.verbose,
            experimental=args.experimental,
            output=filename.with_suffix('.c') if args.dump_source else None,
        )
        binary, _ = mccode_compile(
            instrument,
            binary_path,
            flavor=flavor,
            target=target_kwargs,
            config=config,
            dump_source=args.dump_source,
        )
        print(f'Compiled binary: {binary}')


def mcstas_compile():
    from mccode_antlr import Flavor
    mccode_compile_cmd(Flavor.MCSTAS, prog='mcc-antlr')


def mcxtrace_compile():
    from mccode_antlr import Flavor
    mccode_compile_cmd(Flavor.MCXTRACE, prog='mxc-antlr')
