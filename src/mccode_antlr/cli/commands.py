from mccode_antlr import Flavor


def mccode_script_parse(prog: str):
    from argparse import ArgumentParser, BooleanOptionalAction
    from pathlib import Path

    def resolvable(name: str):
        return None if name is None else Path(name).resolve()

    parser = ArgumentParser(prog=prog, description=f'Convert mccode_antlr-3 instr and comp files to {prog} runtime in C')
    parser.add_argument('filename', type=resolvable, nargs='?', help='.instr file name to be converted')

    parser.add_argument('-o', '--output-file', type=str, help='Output filename for C runtime file')
    parser.add_argument('-I', '--search-dir', action='append', type=resolvable, help='Extra component search directory')
    parser.add_argument('-t', '--trace', action=BooleanOptionalAction, default=True, help="Enable 'trace' mode for instrument display")
    parser.add_argument('-p', '--portable', action=BooleanOptionalAction, default=False, help='Generate portable output for cross-platform compatibility.')
    parser.add_argument('-v', '--version', action='store_true', help='Print the McCode version')
    parser.add_argument('--source', action=BooleanOptionalAction, default=False, help='Embed the instrument source code in the executable')
    parser.add_argument('--main', action=BooleanOptionalAction, default=True, help='Create main(), --no-main for external embedding')
    parser.add_argument('--runtime', action=BooleanOptionalAction, default=True, help='Embed run-time libraries')
    parser.add_argument('--verbose', action=BooleanOptionalAction, default=False, help='Verbose output during conversion')
    parser.add_argument('-g', '--debug', action=BooleanOptionalAction, default=False,
                        help='Emit debugging information in the generated C: #line directives, '
                             'and absolute source paths in SIG_MESSAGE. Without it, source '
                             'locations are named relative to the registry that supplied them, '
                             'so the output does not depend on this machine')
    parser.add_argument('-L', '--line-directives', action=BooleanOptionalAction,
                        default=None,
                        help='Deprecated alias for --debug')
    parser.add_argument('--experimental', action=BooleanOptionalAction, default=False,
                        help='Enable translator features that are not (yet) in upstream McCode; the generated C then differs from what mcstas/mcxtrace produce')
    parser.add_argument('--trust-local-registries', action=BooleanOptionalAction, default=None,
                        help='Trust local registries from a serialized instrument')

    args = parser.parse_args()
    from mccode_antlr.cli._common import configure_logging
    configure_logging(args.verbose)
    if args.line_directives is not None:
        from mccode_antlr.utils import McCodeAntlrDeprecationWarning
        import warnings
        warnings.warn('--line-directives is deprecated since 0.23.0, use --debug instead',
                      McCodeAntlrDeprecationWarning, stacklevel=2)
        args.debug = args.debug or args.line_directives

    if args.version:
        from sys import exit
        from mccode_antlr.version import version
        print(f'mccode_antlr code generator version {version()}')
        print(' Copyright (c) European Spallation Source ERIC, 2023-2025')
        print('Based on McStas/McXtrace version 3')
        print(' Copyright (c) DTU Physics and Risoe National Laboratory, 1997-2023')
        print(' Additions (c) Institut Laue Langevin, 2003-2019')
        print('All rights reserved\n\nComponents are (c) their authors, see component headers.')
        exit(1)

    if args.filename is None:
        parser.error('No input file provided')

    return args


def mccode(flavor: Flavor):
    args = mccode_script_parse(str(flavor).lower() + '-antlr')
    from mccode_antlr.reader import Reader, collect_local_registries
    from mccode_antlr.cli.trust import apply_registry_trust
    from mccode_antlr.translators.c import CTargetVisitor
    config = dict(default_main=args.main,
                  enable_trace=args.trace,
                  portable=args.portable,
                  include_runtime=args.runtime,
                  embed_instrument_file=args.source,
                  verbose=args.verbose,
                  experimental=args.experimental,
                  output=args.output_file if args.output_file is not None else args.filename.with_suffix('.c')
                  )
    apply_registry_trust(args)
    if args.filename.suffix.lower() == '.json':
        from mccode_antlr.io.json import load_json
        from mccode_antlr.reader.registry import with_local_registries
        instrument = with_local_registries(load_json(args.filename), flavor, args.search_dir)
    else:
        # Construct the object which will read the instrument and component files, producing Python objects
        reader = Reader(registries=collect_local_registries(flavor, args.search_dir))
        # Read the provided .instr file, including all specified .instr and .comp files along the way
        instrument = reader.get_instrument(args.filename)

    # Construct the object which will translate the Python instrument to C
    visitor = CTargetVisitor(instrument, flavor=flavor, config=config, verbose=config['verbose'],
                             debug=args.debug)
    # Go through the instrument, finish by writing the output file:
    visitor.save(filename=config['output'])


def mcstas():
    mccode(Flavor.MCSTAS)


def mcxtrace():
    mccode(Flavor.MCXTRACE)
