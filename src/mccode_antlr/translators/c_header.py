import re
import logging
import msgspec
from textwrap import dedent
from .c_listener import CDeclarator
from ..instr import Instr
from mccode_antlr import Flavor

logger = logging.getLogger(__name__)


# C arithmetic type words; a typedef of one (other than these) is not recognised
_NUMERIC_WORDS = {'char', 'short', 'int', 'long', 'float', 'double', 'signed', 'unsigned',
                  '_Bool', 'bool', 'const', 'volatile', 'MCNUM', 'size_t'}


def is_numeric_scalar(declaration: CDeclarator) -> bool:
    """Whether a USERVAR can be read as a double, by particle_getvar and particle_getuservar_byid"""
    if declaration.is_pointer or declaration.is_array or not declaration.dtype:
        return False
    return all(w in _NUMERIC_WORDS or re.fullmatch(r'u?int(_least|_fast)?\d+_t', w)
               for w in declaration.dtype.split())


def header_pre_runtime(
        source: Instr,
        flavor: Flavor,
        config: dict,
        uservars: list[CDeclarator]
):
    from packaging.version import Version
    from mccode_antlr import version
    from mccode_antlr.reader.registry import mccode_registry_version
    from datetime import datetime
    from .c_particle import (
        accessible_struct_members, restorable_struct_members,
        setstate_signature_members, getstate_signature_members, setstate_signature_call
    )

    def jump_line(instance, jump):
        return f'long Jump_{instance.name}_{jump.target}; /* the JUMP connection <from>_<to> */'

    jump_string = '\n'.join([jump_line(i, j) for i in source.components for j in i.jump if j.iterate])

    if Flavor.MCSTAS == flavor:
        particle_struct_lines = [
            "  double vx,vy,vz; /* velocity [m/s] */",
            "  double sx,sy,sz; /* spin [0-1] */",
            "  int mcgravitation; /* gravity-state */",
            "  void *mcMagnet;    /* precession-state */",
            ]
    elif Flavor.MCXTRACE == flavor:
        particle_struct_lines = [
            "  double kx,ky,kz; /* wave-vector */",
            "  double phi, Ex,Ey,Ez; /* phase and electrical field */",
            ]
    else:
        raise ValueError(f'Unknown flavor {flavor.name}')
    
    if Flavor.MCSTAS == flavor or mccode_registry_version() >= Version('v3.6.9'):
        # McStas always allows back propagation
        # McXtrace added this particle struct parameter in v3.6.9
        particle_struct_lines.append("int allow_backprop; /* allow backprop */")

    particle_struct_string = '\n'.join(particle_struct_lines)

    # Append variables from instr USERVARS block to particle struct
    # Also store these strings in the appropriate instrument list for later def/undef as state variables

    uservar_string = '//user variables and comp - injections:\n' if len(uservars) else ''
    uservar_string += '\n'.join([f'  {x.as_struct_member()};' for x in uservars])

    members = list(accessible_struct_members(flavor)) + [x.name for x in uservars]
    # Only numeric scalars can be returned as a double; for the rest *suc reports failure
    readable = list(accessible_struct_members(flavor)) + [x.name for x in uservars if is_numeric_scalar(x)]
    getvar = '\n'.join(
        [f'  if(!str_comp("{x}",name)){{rval=(double)(p->{x});s=0;}}' for x in readable]
    )

    # Array valued names seem OK here, since a user can type-cast correctly
    getvar_void = '\n'.join(
        [f'  if (!str_comp("{x}", name)){{rval=(void * ) & (p->{x});s=0;}}' for x in members]
    )

    # For non-array values we can safely use memcpy (probably)
    members_types = ([(x, y) for x, y in accessible_struct_members(flavor).items()]
                     + [(x.name, x.dtype) for x in uservars if not x.is_array and not x.is_pointer]
                     )
    setvar_void = '\n'.join(
        [f'  if(!str_comp("{x}",name)){{memcpy(&(p->{x}), value, sizeof({y})); rval=0;}}'
         for x, y in members_types]
    )

    # an array -- need to know how many elements we're copying
    setvar_void_array = '\n'.join(
        [f'  if(!str_comp("{x.name}",name)){{memcpy(&(p->{x.name}), value, elements * sizeof({x.dtype})); rval=0;}}'
         for x in uservars if x.is_array or x.is_pointer])

    restore = '\n'.join(
        [f'  p->{x} = p0->{x};' for x in restorable_struct_members(flavor)]
    )

    # ids count all user vars, readable or not
    getuservar_byid = '\n'.join(
        [f'  case {i}: {{rval=(double)(p->{x.name}); s=0; break;}}'
         for i, x in enumerate(uservars) if is_numeric_scalar(x)])

    uservar_init = ''
    experimental = config.get('experimental', False)
    for x in uservars:
        if experimental and x.init is not None and isinstance(x.declare, str):
            # Not (yet) upstream: apply any USERVARS initializer to every new particle.
            # Arrays cannot be assigned, so initialize a same-shaped local and copy it.
            if x.is_array:
                local = msgspec.structs.replace(x, declare='_mccode_uservar_init')
                uservar_init += (f'\n{{ {local.as_struct_member()} = {x.init}; '
                                 f'memcpy(p->{x.name}, _mccode_uservar_init, sizeof(p->{x.name})); }}')
            else:
                uservar_init += f'\np->{x.name}={x.init};'
        elif (x.dtype not in ('double', 'MCNUM', 'int') and x.init is None) or x.is_pointer or x.is_array:
            if experimental and x.init is None:
                # Not (yet) upstream: start every particle from zero, so arrays and structs are
                # zeroed, pointers NULL and char arrays empty, terminated strings.
                uservar_init += f'\nmemset(&(p->{x.name}), 0, sizeof(p->{x.name}));'
                continue
            array_str = ' array' if x.is_pointer or x.is_array else ''
            logger.warning(f'USERVAR {x.name} is of type {x.dtype}{array_str} and may need specific '
                           'per-particle initialization through an EXTEND block')
        else:
            uservar_init += f'\np->{x.name}={0 if x.init is None else x.init};'

    mcsetstate = ', '.join(f'{t} {n}' for n, t in setstate_signature_members(flavor).items())
    mcgetstate = ', '.join(f'{t} {n}' for n, t in getstate_signature_members(flavor).items())
    mcinitstate = ', '.join(setstate_signature_call(flavor))

    contents = dedent(f"""/* Automatically generated file. Do not edit.
     * Format:     ANSI C 99 source code
     * Creator:    {flavor} {mccode_registry_version()} <{flavor.url()}>
     * Generator:  mccode-antlr {version()} <https://github.com/mccode-dev/mccode-antlr.git>
     * Instrument: {source.source} ({source.name})
     * Date: {datetime.now()}
     * File: {config.get('output')}
     * CFLAGS={' '.join(source.decoded_flags())}
     */

    #ifndef WIN32
    #  ifndef OPENACC
    #    define _GNU_SOURCE
    #  endif
    #  define _POSIX_C_SOURCE 200809L
    #endif
    /* In case of cl.exe on Windows, suppress warnings about #pragma acc
       Transferred from https://github.com/mccode-dev/McCode/commit/0e2785a2d3fd742d46597139234dbc47e56344bb 
    */
    #ifdef _MSC_EXTENSIONS
    #pragma warning(disable: 4068)
    #endif
     
    #define MCCODE_STRING "{flavor} {mccode_registry_version()} (mccode-antlr {version()})"
    #define FLAVOR "{str(flavor).lower()}"
    #define FLAVOR_UPPER "{str(flavor).upper()}"
    {'#define MC_USE_DEFAULT_MAIN' if config.get('default_main') else ''}
    {'#define MC_TRACE_ENABLED' if config.get('enable_trace') else ''}
    {'#define MC_PORTABLE' if config.get('portable') else ''}
    
    #include <string.h>
    #include <inttypes.h>
    
    typedef double MCNUM;
    typedef struct {{MCNUM x, y, z;}} Coords;
    typedef MCNUM Rotation[3][3];
    #define MCCODE_BASE_TYPES
    
    /* available random number generators */
    #define _RNG_ALG_MT         1
    #define _RNG_ALG_KISS       2
    /* selection of random number generator */
    #ifndef RNG_ALG
    #  define RNG_ALG  _RNG_ALG_KISS
    #endif
    #if RNG_ALG == _RNG_ALG_MT // MT 
    #define randstate_t uint32_t
    #define RANDSTATE_LEN 1
    #elif RNG_ALG == _RNG_ALG_KISS  // KISS
    #define randstate_t uint64_t
    #define RANDSTATE_LEN 7
    #endif

    #ifndef MC_NUSERVAR
    #define MC_NUSERVAR 10
    #endif
    
    /* Particle JUMP control logic */
    struct particle_logic_struct {{
      int dummy;{jump_string}
    }};
    struct _struct_particle {{
      double x,y,z; /* position [m] */
      {particle_struct_string}
      /* Generic Temporaries: */
      /* May be used internally by components e.g. for special */
      /* return-values from functions used in trace, thusreturned via */
      /* particle struct. (Example: Wolter Conics from McStas, silicon slabs.) */
      double _mctmp_a; /* temp a */
      double _mctmp_b; /* temp b */
      double _mctmp_c; /* temp c */
      randstate_t randstate[RANDSTATE_LEN];
      double t, p;    /* time, event weight */
      long long _uid;  /* Unique event ID */
      long _index;     /* component index where to send this event */
      long _absorbed;  /* flag set to TRUE when this event is to be removed/ignored */
      long _scattered; /* flag set to TRUE when this event has interacted with the last component instance */
      long _restore;   /* set to true if neutron event must be restored */
    #ifdef FUNNEL
      long _split;     /* number of copies at the next SPLIT */
    #endif
      long flag_nocoordschange;   /* set to true if particle is jumping */
      struct particle_logic_struct _logic;
      {uservar_string}
    }};
    typedef struct _struct_particle _class_particle;
    
    _class_particle _particle_global_randnbuse_var;
    _class_particle* _particle = &_particle_global_randnbuse_var;
    
    // Below lines relating to mcgenstate / setstate are in principle McStas - centric, we ought to generate
    //this function based on "project"
    #pragma acc routine
    _class_particle mcgenstate(void);
    #pragma acc routine
    _class_particle mcsetstate({mcsetstate});
    #pragma acc routine
    _class_particle mcgetstate({mcgetstate});
    
    extern int mcgravitation;      /* flag to enable gravitation */
    #pragma acc declare create ( mcgravitation )
    int mcallowbackprop;        
    #pragma acc declare create ( mcallowbackprop )
    
    _class_particle mcgenstate(void) {{
      _class_particle particle = mcsetstate({mcinitstate});
      return(particle);
    }}
    /*Generated user variable handlers:*/
    
    #pragma acc routine
    double particle_getvar(_class_particle *p, char *name, int *suc);
    
    #ifdef OPENACC
    #pragma acc routine
    int str_comp(char *str1, char *str2);
    #endif
    
    double particle_getvar(_class_particle *p, char *name, int *suc){{
    #ifndef OPENACC
    #define str_comp strcmp
    #endif
      int s=1;
      double rval=0;
    {getvar}  
      if (suc!=0x0) {{*suc=s;}}
      return rval;
    }}
    
    #pragma acc routine
    void* particle_getvar_void(_class_particle *p, char *name, int *suc);\n
    #ifdef OPENACC
    #pragma acc routine
    int str_comp(char *str1, char *str2);
    #endif
    
    void* particle_getvar_void(_class_particle *p, char *name, int *suc){{
    #ifndef OPENACC
    #define str_comp strcmp
    #endif
      int s=1;
      void* rval=0;
    {getvar_void}
      if (suc!=0x0) {{*suc=s;}}
      return rval;
    }}
    
    #pragma acc routine
    int particle_setvar_void(_class_particle *, char *, void*);\n
    int particle_setvar_void(_class_particle *p, char *name, void* value){{
    #ifndef OPENACC
    #define str_comp strcmp
    #endif
      int rval=1;
    {setvar_void}  
      return rval;
    }}
    
    #pragma acc routine
    int particle_setvar_void_array(_class_particle *, char *, void*, int);
    
    int particle_setvar_void_array(_class_particle *p, char *name, void* value, int elements){{
    #ifndef OPENACC
    #define str_comp strcmp
    #endif
      int rval=1;
    {setvar_void_array}
      return rval;
    }}
    
    // Function to handle a particle restore of physical particle params
    #pragma acc routine
    void particle_restore(_class_particle *p, _class_particle *p0);
    void particle_restore(_class_particle *p, _class_particle *p0) {{
      {restore}
      p->_absorbed=0; p->_restore=0;
    }}
    
    #pragma acc routine
    double particle_getuservar_byid(_class_particle *p, int id, int *suc){{
      int s=1;
      double rval=0;
      switch(id){{
    {getuservar_byid}
      }}
      if (suc!=0x0) {{*suc=s;}}
      return rval;
    }}
    
    #pragma acc routine
    void particle_uservar_init(_class_particle *p){{
    {uservar_init}
    }}
    """)
    return contents


def header_post_runtime(source, flavor: Flavor, config: dict, include_path, data_path=None):
    from ..common.utilities import escape_str_for_c

    def source_file_contents():
        from pathlib import Path
        from os import access, R_OK
        if source.source is None and config.get('embed_instrument_file'):
            raise RuntimeError('Requested source embedding, but no source file provided!')
        elif source.source is None:
            return 'Instrument source code is not embedded in this executable.'
        path = Path(source.source)
        if config.get('embed_instrument_file') and path.exists() and access(path, R_OK):
            from mccode_antlr.common.encoding import read_source_text
            return escape_str_for_c(read_source_text(path))
        message = f"Instrument {source.name} source code "
        message += f"from {escape_str_for_c(source.source)} is not embedded in this executable.\\n"
        message += f"Use --source option when running {config.get('flavor')}"
        return message

    # The MCSTAS/MCXTRACE macro is used by read_table-lib.c as the fallback search root:
    # it looks for data files at $FLAVOR/data/<name>.  Use data_path when provided so the
    # compiled instrument can find Pooch-cached data files without any extra setup.
    flavor_path = data_path if data_path is not None else include_path

    main_file_string = 'int main(int argc, char *argv[]){return mccode_main(argc, argv);}'
    contents = dedent(f"""
    /* *****************************************************************************
     * Start of instrument '{source.name}' generated code
    ***************************************************************************** */
    
    #ifdef MC_TRACE_ENABLED
    int traceenabled = 1;
    #else
    int traceenabled = 0;
    #endif
    #define {str(flavor).upper()} "{escape_str_for_c(str(flavor_path))}"
    int   defaultmain         = {1 if config.get("default_main") else 0};
    char  instrument_name[]   = "{source.name}";
    char  instrument_source[] = "{escape_str_for_c(source.source)}";
    char *instrument_exe      = NULL; /* will be set to argv[0] in main */
    char instrument_code[] = "{source_file_contents()}";
    {main_file_string if config.get('default_main') else ''}
    """)
    return contents
