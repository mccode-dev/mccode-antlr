from __future__ import annotations

import hashlib
import os
import sys
import pooch
from contextlib import contextmanager
from functools import cache
from pathlib import Path, PurePosixPath
from re import Pattern
from typing import Type, Any
from msgspec import Struct
import requests
from time import sleep, time
from packaging.version import Version, InvalidVersion

from mccode_antlr.version import version as mccode_antlr_version
from mccode_antlr import Flavor
from mccode_antlr.common import TextWrapper

import logging

logger = logging.getLogger(__name__)


def _decode_stored_bytes(value) -> bytes:
    """Decode one entry of an InMemoryRegistry `files` mapping

    Values are base64, as written by InMemoryRegistry.file_contents. They are not
    sniffed: short component sources such as 'abcd' are themselves valid base64,
    so guessing between text and base64 could silently corrupt an entry. Callers
    building a registry by hand use add()/add_comp(), which take text or bytes.
    """
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        from base64 import b64decode
        try:
            return b64decode(value.encode('ascii'), validate=True)
        except Exception as error:
            raise ValueError('InMemoryRegistry `files` values must be base64; use '
                             'add()/add_comp() to store text or bytes') from error
    raise TypeError(f'Cannot store {type(value).__name__} in an InMemoryRegistry')


def _dedupe_identical_paths(paths: list[Path]) -> Path | None:
    """Given >=2 candidate file paths for the same lookup, return a single path
    deterministically if -- and only if -- every candidate has identical content
    (same sha256 hash). Which physical copy is picked doesn't matter in that case,
    but the choice must be stable across runs so repeated lookups (and any
    downstream caching) don't flip-flop between identical copies. Returns None if
    contents differ, i.e. still genuinely ambiguous.
    """
    if len(paths) < 2:
        return paths[0] if paths else None
    hashes = set()
    for p in paths:
        try:
            hashes.add(hashlib.sha256(p.read_bytes()).hexdigest())
        except OSError:
            return None
        if len(hashes) > 1:
            return None
    return sorted(paths, key=str)[0]


@contextmanager
def _download_lock(target: Path, timeout: float = 600.0):
    """Hold a lock file next to *target* while it is downloaded, so that only one
    process puts it in place. Otherwise, on Windows, a process replacing the file
    makes the others fail to replace or read it ("Permission denied"). A lock
    older than *timeout* seconds is taken over (left by a process that died)."""
    lock = target.with_name(target.name + '.lock')
    waited = 0.0
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            pass
        try:
            stale = os.stat(lock).st_mtime < time() - timeout
        except OSError:  # removed in the meantime (or being removed, on Windows)
            stale = False
        if stale or waited > timeout:
            try:
                os.unlink(lock)
            except OSError:
                pass
            waited = 0.0
        else:
            sleep(0.05)
            waited += 0.05
    try:
        yield
    finally:
        try:
            os.unlink(lock)
        except OSError:
            pass


def pooch_fetch(pooch_instance, filename: str) -> Path:
    """pooch_instance.fetch(filename), safe for parallel downloads into one cache.
    Creating the directory here is a workaround until
    https://github.com/fatiando/pooch/pull/554 is released."""
    directory = getattr(pooch_instance, 'abspath', None)
    if directory is not None:
        target = Path(directory, filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            with _download_lock(target):
                return _pooch_fetch_retried(pooch_instance, filename)
    return _pooch_fetch_retried(pooch_instance, filename)


def _pooch_fetch_retried(pooch_instance, filename: str) -> Path:
    for attempt in range(5):
        try:
            return Path(pooch_instance.fetch(filename))
        except PermissionError:
            # On Windows, another process may be moving the same file into place
            # (not fixed by the pooch PR above):
            if attempt == 4:
                raise
            sleep(0.1 * (attempt + 1))


def _dedupe_identical_registry_entries(pooch_instance, names: list[str]) -> str | None:
    """Like _dedupe_identical_paths, but for a pooch-backed remote registry: pooch's
    registry index already stores a content hash per file (`pooch_instance.registry`
    maps relative name -> "algo:hexhash"), so ambiguous matches can be deduplicated
    from that index alone -- no need to download file contents just to hash them.
    Returns None (still ambiguous) if any candidate is missing a hash or the hashes
    differ.
    """
    if len(names) < 2:
        return names[0] if names else None
    hashes = {pooch_instance.registry.get(n) for n in names}
    if len(hashes) == 1 and None not in hashes:
        return sorted(names)[0]
    return None


def _fetch_registry_with_retry(url, max_retries=3, timeout=10):
    """Fetch a registry file with retry logic for gateway timeouts"""
    for attempt in range(max_retries):
        try:
            r = requests.get(url, timeout=timeout)
            if r.ok:
                return r
            # If we get a gateway timeout (502, 503, 504), retry
            if r.status_code in (502, 503, 504) and attempt < max_retries - 1:
                wait_time = 2 ** attempt  # exponential backoff: 1s, 2s, 4s
                logger.warning(f"Gateway timeout ({r.status_code}), retrying in {wait_time}s...")
                sleep(wait_time)
                continue
            return r
        except requests.exceptions.Timeout:
            if attempt < max_retries - 1:
                wait_time = 2 ** attempt
                logger.warning(f"Request timeout, retrying in {wait_time}s...")
                sleep(wait_time)
                continue
            raise
        except requests.exceptions.RequestException as e:
            if attempt < max_retries - 1:
                wait_time = 2 ** attempt
                logger.warning(f"Request failed: {e}, retrying in {wait_time}s...")
                sleep(wait_time)
                continue
            raise

    raise RuntimeError(f"Failed to retrieve {url} after {max_retries} attempts")


def ensure_regex_pattern(pattern):
    import re
    if not isinstance(pattern, Pattern) and isinstance(pattern, str):
        pattern = re.compile(pattern)
    if not isinstance(pattern, Pattern):
        raise RuntimeError("No valid regex pattern from input")
    return pattern


def simple_url_validator(url: str, file_ok=False):
    from urllib.parse import urlparse

    if not isinstance(url, str):
        return False
    try:
        result = urlparse(url)
    except AttributeError:
        return False
    if not result.scheme:
        return False
    if file_ok:
        if result.scheme == 'file':
            logger.warning("Constructing a RemoteRegistry for a file:// URL will likely duplicate files")
        if result.scheme != 'file' and not result.netloc:
            return False
    elif not result.netloc:
        return False
    return True


def _fetch(pooch_instance, filename: str, name: str) -> Path:
    """pooch_fetch, optionally reporting downloads on one updating line."""
    from mccode_antlr.config import config
    if not config['mccode_pooch']['compact_download_messages'].get(bool):
        return pooch_fetch(pooch_instance, filename)
    directory = pooch_instance.abspath
    cached = Path(directory, filename).exists()
    pooch_logger = pooch.get_logger()
    level = pooch_logger.level
    pooch_logger.setLevel('WARNING')
    try:
        path = pooch_fetch(pooch_instance, filename)
    finally:
        pooch_logger.setLevel(level)
    if not cached:
        # Counted on disk, so no state is kept:
        n = sum(Path(directory, f).exists() for f in pooch_instance.registry_files)
        line = f'mccode-antlr: {n} {name} file{"" if n == 1 else "s"} in the local cache'
        # Padded to cover a longer previous line (e.g. of another registry):
        print(f'\r{line:66}', end='', file=sys.stderr, flush=True)
    return path


class Registry:
    name = None
    root = None
    pooch = None
    version = None
    priority: int = 0

    def __str__(self):
        return self.to_string(TextWrapper())

    def __hash__(self):
        return hash(str(self))

    def to_string(self, wrapper):
        from io import StringIO
        output = StringIO()
        self.to_file(output, wrapper)
        return output.getvalue()

#    def to_file(self, output, wrapper):
#        print(f'Registry<{self.name=},{self.root=},{self.pooch=},{self.version=},{self.priority=}>', file=output)

    def _inner_specification_parts(self, wrapper) -> list[str]:
        return [self.name, self.root, self.pooch, self.version]

    def specification_parts(self, wrapper=None) -> list[str]:
        return self._inner_specification_parts(wrapper if wrapper else TextWrapper())

    def specification_string(self) -> str:
        return ' '.join(self.specification_parts())
        
    def to_file(self, output, wrapper):
        print(wrapper.line('Registry:', self.specification_parts(wrapper)), file=output)

    def known(self, name: str, ext: str = None, strict: bool = False):
        pass

    def unique(self, name: str):
        pass

    def fullname(self, name: str, ext: str = None):
        pass

    def is_available(self, name: str, ext: str = None):
        pass

    def path(self, name: str, ext: str = None) -> Path:
        pass

    def filenames(self) -> list[str]:
        pass

    def search(self, regex: Pattern):
        """Return filenames containing the regex pattern, uses regex search"""
        regex = ensure_regex_pattern(regex)
        return [x for x in self.filenames() if regex.search(x) is not None]

    def match(self, regex: Pattern):
        """Return regex *matching* registered file names -- which *start* with the regex pattern"""
        regex = ensure_regex_pattern(regex)
        return [x for x in self.filenames() if regex.match(x) is not None]

    def contents(self, *args, **kwargs):
        """Return the text contents of a Registry file"""
        from mccode_antlr.common.encoding import read_source_text
        return read_source_text(self.path(*args, **kwargs))


def _name_plus_suffix(name: str, suffix: str = None):
    path = Path(name)
    if suffix is not None and path.suffix != suffix:
        return path.with_suffix(f'{path.suffix}{suffix}').as_posix()
    return path.as_posix()


def find_registry_file(name: str):
    """Find a registry file in the mccode_antlr package"""
    from importlib.resources import files
    from importlib.metadata import distribution
    from json import loads
    if isinstance(name, Path):
        name = name.as_posix()
    if name is None or _escapes_package(name):
        logger.warning(f'Refusing to look for registry file {name!r} outside of mccode_antlr package')
        return None
    if files('mccode_antlr').joinpath(name).is_file():
        return files('mccode_antlr').joinpath(name)
    info = loads(distribution('mccode_antlr').read_text('direct_url.json'))
    if 'dir_info' in info and 'editable' in info['dir_info'] and info['dir_info']['editable'] and 'url' in info:
        path = Path(info['url'].split('file://')[1]).joinpath('mccode_antlr', name)
        return path if path.is_file() else None
    return None

def _escapes_package(name: str) -> bool:
    candidate = PurePosixPath(str(name).replace('\\', '/'))
    return candidate.is_absolute() or '..' in candidate.parts

def _safe_cache_component(value: str, fallback: str) -> str:
    if value is None:
        return fallback
    cleaned = str(value).strip().replace('\\', '/')
    cleaned = cleaned.rsplit('/', 1)[-1]  # discard any directory
    if cleaned in ('', '.', '..') or cleaned.startswith('.'):
        return fallback
    return cleaned


class RemoteRegistry(Registry):
    def __init__(self, name: str, url: str | None, version: str | None, filename: str | None, priority: int = 0):
        self.name = name
        self.url = url
        self.version = version
        self.filename = filename
        self.priority = priority
        self._pooch = None

    @property
    def pooch(self):
        """Delay-built pooch index to avoid network/file IO"""
        if self._pooch is None:
            self._pooch = self._build_pooch()
        return self._pooch

    @pooch.setter
    def pooch(self, value):
        self._pooch = value

    def _build_pooch(self):
        return None

    def __hash__(self):
        return hash(str(self))

    def __eq__(self, other):
        if not isinstance(other, RemoteRegistry):
            return False
        return other.name == self.name and other.url == self.url and other.version == self.version and other.filename == self.filename

    @classmethod
    def file_keys(cls) -> tuple[str, ...]:
        return 'name', 'url', 'version', 'filename'

    def file_contents(self) -> dict[str, str]:
        return {key: getattr(self, key) or '' for key in self.file_keys()}

    def _inner_specification_parts(self, wrapper) -> list[str]:
        filename = self.filename or f'{self.name}-registry.txt'
        return [self.name, wrapper.url(self.url or ''), self.version or '', filename]
        
#    def to_file(self, output, wrapper):
#        print(wrapper.line('Registry:', self.specification_parts(wrapper)), file=output)

    def known(self, name: str, ext: str = None, strict: bool = False):
        compare = _name_plus_suffix(name, ext)
        # the files *in* the registry are already posix paths, so that makes life easier
        if any(Path(x).name == compare for x in self.pooch.registry_files):
            return True
        if strict:
            return False
        # fall back to matching without the extension:
        if any(Path(x).stem == compare for x in self.pooch.registry_files):
            return True
        # Or matching *any* file that contains name
        return any(name in x for x in self.pooch.registry_files)

    def unique(self, name: str):
        return sum(name in x for x in self.pooch.registry_files) == 1

    def fullname(self, name: str, ext: str = None, exact: bool = True):
        compare = _name_plus_suffix(name, ext)
        # the files *in* the registry are already posix paths, so that makes life easier
        # first step, exact match:
        for registry_file in self.pooch.registry_files:
            if registry_file == compare:
                return registry_file
        # second step, exact match to filename:
        for registry_file in self.pooch.registry_files:
            if Path(registry_file).parts[-1] == compare:
                return registry_file
        # fall back to matching without the extension:
        if not exact:
            for registry_file in self.pooch.registry_files:
                if Path(registry_file).with_suffix('').as_posix() == compare:
                    return registry_file
            # nearly-giving-up match filename without extension against the comparison
            for registry_file in self.pooch.registry_files:
                if Path(registry_file).with_suffix('').parts[-1] == compare:
                    return registry_file
        # Or matching *any* file that contains name
        matches = list(filter(lambda x: name in x, self.pooch.registry_files))
        if len(matches) == 1:
            return matches[0]
        if len(matches) == 0:
            raise RuntimeError(f'No match for {compare} or {name} in {self.name}')
        deduped = _dedupe_identical_registry_entries(self.pooch, matches)
        if deduped is not None:
            return deduped
        raise RuntimeError(f'More than one match for {name}:{ext} in {self}: {", ".join(matches)}')

    def is_available(self, name: str, ext: str = None, exact: bool = True):
        return self.pooch.registry_files(self.fullname(name, ext, exact))

    def path(self, name: str, ext: str = None, exact: bool = True) -> Path:
        return _fetch(self.pooch, self.fullname(name, ext, exact), self.name)

    def filenames(self) -> list[str]:
        return [x for x in self.pooch.registry_files]


class ModuleRemoteRegistry(RemoteRegistry):
    def __init__(self, name: str, url: str, filename=None, version=None, priority: int = 0):
        super().__init__(name, url, version, filename, priority)

    def _build_pooch(self):
        safe_name = _safe_cache_component(self.name, "unnamed")
        instance = pooch.create(
            path=pooch.os_cache(f'mccode_antlr/mccode_antlr-{safe_name}'),
            base_url=self.url,
            version=self.version or mccode_antlr_version(),
            version_dev="main",
            registry=None,
        )
        if isinstance(self.filename, Path):
            instance.load_registry(self.filename)
        else:
            filepath = find_registry_file(self.filename)
            if filepath is None:
                raise RuntimeError(f"Provided filename {self.filename} is not a path or file packaged with this module")
            instance.load_registry(filepath)
        return instance


class GitHubRegistry(RemoteRegistry):
    def __init__(self, name: str, url: str, version: str, filename: str | None = None,
                 registry: str | dict | None = None, priority: int = 0):

        if filename is None:
            filename = f'{name}-registry.txt'
        super().__init__(name, url, version, filename, priority)

        # If registry is a string url, we expect the registry file to be available from _that_ url
        self._stashed_registry = None
        if isinstance(registry, str) and simple_url_validator(registry, file_ok=True):
            self._stashed_registry = registry
        self._registry_dict = registry if isinstance(registry, dict) else None

    def _build_pooch(self):
        from os import access, R_OK, W_OK
        registry = self._registry_dict
        if registry is None and self._stashed_registry:
            registry = f'{self._stashed_registry}/raw/{self.version}/'

        safe_name = _safe_cache_component(self.name, "unnamed")
        safe_version = _safe_cache_component(self.version, "unversioned")
        registry_file = self.filename or 'pooch-registry.txt'
        safe_file = _safe_cache_component(registry_file, 'pooch_registry.txt')

        base_url = f'{self.url}/raw/{self.version}/'
        cache_path = pooch.os_cache(f'mccodeantlr/{safe_name}')
        registry_file_path = cache_path.joinpath(safe_version, safe_file)
        if registry_file_path.exists() and registry_file_path.is_file() and access(registry_file_path, R_OK):
            for attempt in range(5):
                try:
                    with registry_file_path.open('r', encoding='utf-8') as file:
                        registry = {k: v for k, v in [x.strip().split(maxsplit=1) for x in file.readlines() if len(x)]}
                    break
                except PermissionError:  # On Windows, while another process replaces it
                    if attempt == 4:
                        raise
                    sleep(0.1 * (attempt + 1))
        else:
            # We allow a full-dictionary to be provided, otherwise we expect the registry file to be available from the
            # base_url where all subsequent files are also expected to be available
            if not isinstance(registry, dict):
                r = _fetch_registry_with_retry((registry or base_url) + registry_file)
                if not r.ok:
                    raise RuntimeError(f"Could not retrieve {r.url} because {r.reason}")
                registry = {k: v for k, v in [x.split(maxsplit=1) for x in r.text.split('\n') if len(x)]}
            # stash-away the registry file to be re-read next time
            check = registry_file_path.parent
            last = Path('/')
            while not check.exists() and check != last:
                last, check = check, check.parent
            # check is now a directory that exists, it may be the root of the filesystem
            if access(check, W_OK):
                from os import getpid
                registry_file_path.parent.mkdir(parents=True, exist_ok=True)
                # Write-then-rename so a concurrent reader never sees a partial file.
                tmp = registry_file_path.with_name(f'{registry_file_path.name}.{getpid()}.tmp')
                tmp.write_text('\n'.join([f'{k} {v}' for k, v in registry.items()]), encoding='utf-8')
                try:
                    tmp.replace(registry_file_path)
                except OSError:  # e.g. on Windows, if another process is reading it
                    tmp.unlink(missing_ok=True)
            else:
                logger.warning(f'Can not output {registry_file_path}, you lack write permissions for {check}')

        version = self.version if self.version and self.version.startswith('v') else None

        return pooch.create(
            path=cache_path,
            base_url=base_url,
            version=version,
            version_dev="main",
            registry=registry,
        )

    @property
    def registry(self):
        return self._stashed_registry

    def _inner_specification_parts(self, wrapper):
        filename = self.filename or f'{self.name}-registry.txt'
        items = [self.name, wrapper.url(self.url or ''), self.version or '', filename]
        if self._stashed_registry:
            items.append(wrapper.url(self._stashed_registry))
        return items
        

    def file_contents(self) -> dict[str, str]:
        fc = super().file_contents()
        fc['registry'] = self._stashed_registry or ''
        return fc

    @classmethod
    def file_keys(cls) -> tuple[str, ...]:
        return super().file_keys() + ('registry',)


NON_RECURSIVE_SPECIFICATION = 'non-recursive'


def _as_recursive(value) -> bool:
    """Coerce a serialized LocalRegistry 'recursive' flag back to a bool.

    Round-trips hand this back as a numpy bool (HDF5 attribute), a string (a
    specification token or JSON), or None (files written before the flag
    existed, which described recursive registries).
    """
    if value is None or value == '':
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ('false', '0', 'no', NON_RECURSIVE_SPECIFICATION)
    return bool(value)


class LocalRegistry(Registry):
    def __init__(self, name: str, root: str, priority: int = 10, recursive=True):
        self.name = name
        self.root = Path(root)
        self.version = mccode_antlr_version()
        self.priority = priority
        # A recursive registry is a whole searchable tree, as -I/--search-dir and
        # the configured component directories are. A non-recursive one holds only
        # the files directly in root -- what `mcstas` does for the working
        # directory, which it never descends into.
        self.recursive = _as_recursive(recursive)
        self._index = None  # lazy basename -> [paths] index of root's contents

    def __repr__(self):
        return (f'LocalRegistry({self.name!r}, {self.root!r}, {self.priority!r}, '
                f'recursive={self.recursive!r})')

    def __hash__(self):
        return hash(str(self))

    def file_contents(self):
        return {'name': self.name, 'root': self.root.as_posix(), 'priority': self.priority,
                'recursive': self.recursive}

    def _inner_specification_parts(self, wrapper=None) -> list[str]:
        parts = [self.name, wrapper.url(self.root.as_posix())]
        # Only non-default behaviour is spelled out, so specifications for the
        # usual recursive registry are unchanged.
        if not self.recursive:
            parts.append(NON_RECURSIVE_SPECIFICATION)
        return parts

    def _filetype_iterator(self, filetype: str):
        return self.root.glob(f'**/*.{filetype}' if self.recursive else f'*.{filetype}')

    def _file_index(self) -> dict[str, list[Path]]:
        # Every _file_iterator call is a full recursive walk of root (~0.2s for
        # mcstas-comps), and one translation makes many such calls (known/
        # fullname/path per data file, component lookups, ...). Walk once per
        # registry instance instead; the tree is static for a translation's
        # lifetime. Includes directories, matching glob('**/name') semantics.
        if self._index is None:
            import os
            index: dict[str, list[Path]] = {}
            if self.recursive:
                for dirpath, dirnames, filenames in os.walk(self.root):
                    base = Path(dirpath)
                    for n in dirnames + filenames:
                        index.setdefault(n, []).append(base / n)
            else:
                try:
                    names = os.listdir(self.root)
                except OSError:
                    names = []
                for n in names:
                    index[n] = [self.root / n]
            self._index = index
        return self._index

    def _file_iterator(self, name: str):
        # The index only answers plain basenames -- glob metacharacters or an
        # embedded path separator still need real glob matching.
        if any(c in name for c in '*?[') or '/' in name or '\\' in name:
            return self.root.glob(f'**/{name}' if self.recursive else name)
        return iter(self._file_index().get(name, []))

    def _exact_file_iterator(self, name: str):
        return self.root.glob(name)

    def known(self, name: str, ext: str = None, strict: bool = False):
        compare = _name_plus_suffix(name, ext)
        return len(list(self._file_iterator(compare))) > 0

    def unique(self, name: str):
        return len(list(self._file_iterator(name))) == 1

    def fullname(self, name: str, ext: str = None, exact: bool = False):
        compare = _name_plus_suffix(name, ext)
        # Candidate sets that had several entries which _dedupe_identical_paths
        # refused to collapse, i.e. real ambiguities. A later stage can legitimately
        # find nothing at all, so without remembering these an ambiguous lookup
        # ends up reported as "No match" -- the opposite of what happened.
        ambiguous: list[list[Path]] = []

        def resolve(candidates: list[Path]):
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1:
                if (deduped := _dedupe_identical_paths(candidates)) is not None:
                    return deduped
                ambiguous.append(candidates)
            return None

        # Complete match, then a complete match if name is missing the extension
        for candidates in (self._exact_file_iterator(compare), self._exact_file_iterator(name)):
            if (found := resolve(list(candidates))) is not None:
                return found
        if not exact:
            for candidates in (self._file_iterator(compare), self._file_iterator(name)):
                if (found := resolve(list(candidates))) is not None:
                    return found
        # Or matching *any* file that contains name
        if (found := resolve(list(self._file_iterator(name)))) is not None:
            return found
        if ambiguous:
            distinct = sorted({p for candidates in ambiguous for p in candidates}, key=str)
            listing = '\n'.join(f'  {p}' for p in distinct)
            raise RuntimeError(
                f'Ambiguous match for {compare} under {self.root}: {len(distinct)} '
                f'candidates with differing contents\n{listing}\n'
                'Narrow the search with -I/--search-dir, or remove the duplicates.'
            )
        raise RuntimeError(f'No match for {compare} or {name} under {self.root}')

    def is_available(self, name: str, ext: str = None):
        return self.known(name, ext)

    def path(self, name: str, ext: str = None, exact: bool = False) -> Path:
        return self.fullname(name, ext, exact)  # (which includes root)

    def filenames(self) -> list[str]:
        return [str(x) for x in self.root.glob('**' if self.recursive else '*')]

    def __eq__(self, other):
        if not isinstance(other, Registry):
            return False
        if other.name != self.name:
            return False
        if other.root != self.root:
            return False
        if getattr(other, 'recursive', True) != self.recursive:
            return False
        return True


@cache
def _registry_type_map() -> dict[str, type]:
    """Accepted spellings of a registry type in a serialized artifact.

    Written as the bare class name or fully-qualified module path which are likely
    to break if class definitions are moved within the module.
    """
    types = (
        GitHubRegistry, LocalRegistry, RemoteRegistry, ModuleRemoteRegistry,
        InMemoryRegistry
    )
    return {k.__name__: k for k in types} | {str(k): k for k in types}


class SerializableRegistry(Struct):
    registry_type: str
    registry_data: dict[str, Any]

    def __hash__(self):
        from msgspec.json import encode
        payload = encode(dict(sorted(self.registry_data.items())))
        return hash((self.registry_type, payload))

    @classmethod
    def from_registry(cls, registry: Any):
        return cls(type(registry).__name__, registry.file_contents())

    def to_registry(self) -> Any:
        return self._construct(self.registry_type, self.registry_data)

    @classmethod
    def from_dict(cls, args: dict):
        return cls._construct(args['registry_type'], args['registry_data'])

    @staticmethod
    def _construct(registry_type: str, registry_data: dict[str, Any]):
        nt = _registry_type_map()
        if registry_type not in nt:
            raise RuntimeError(f'Unknown registry type {registry_type}')
        return nt[registry_type](**registry_data)


class InMemoryRegistry(Registry):
    def __init__(self, name, priority: int = 100, files=None, origins=None, **components):
        self.name = name
        self.version = mccode_antlr_version()
        self.priority = priority
        self.files: dict[str, bytes] = {}
        for key, value in (files or {}).items():
            self.files[key] = _decode_stored_bytes(value)
        self.origins: dict[str, str] = dict(origins or {})
        for key, value in components.items():
            self.add_comp(key, value)
        self._materialized: set[str] = set()

    @property
    def components(self) -> dict[str, str]:
        out = {}
        for key, value in self.files.items():
            try:
                out[key] = value.decode('utf-8')
            except UnicodeDecodeError:
                continue
        return out

    def add(self, name: str, definition, origin: str | None = None):
        self.files[name] = definition.encode('utf-8') if isinstance(definition, str) else bytes(definition)
        if origin is not None:
            self.origins[name] = origin

    def add_comp(self, name: str, definition, origin: str | None = None):
        if not name.lower().endswith('.comp'):
            name += '.comp'
        self.add(name, definition, origin=origin)

    def add_instr(self, name: str, definition, origin: str | None = None):
        if not name.lower().endswith('.instr'):
            name += '.instr'
        self.add(name, definition, origin=origin)

    @classmethod
    def file_keys(cls) -> tuple[str, ...]:
        return 'name', 'priority', 'files', 'origins'

    def file_contents(self) -> dict:
        from base64 import b64encode
        return {
            'name': self.name,
            'priority': self.priority,
            'files': {k: b64encode(v).decode('ascii') for k, v in self.files.items()},
            'origins': dict(self.origins),
        }

    def filenames(self) -> list[str]:
        return list(self.files.keys())

    def fullname(self, name: str, ext: str | None = None):
        full_name = name if ext is None else name + ext
        return full_name if full_name in self.files else None

    def known(self, name: str, ext: str | None = None, strict: bool = False):
        return self.fullname(name, ext=ext) is not None

    def is_available(self, name: str, ext: str | None = None):
        return self.known(name, ext)

    def unique(self, name: str):
        return sum(1 for key in self.files if name in key) == 1

    def contents_bytes(self, name: str, ext: str | None = None) -> bytes:
        full_name = self.fullname(name, ext=ext)
        if full_name is None:
            err_name = name if ext is None else name + ext
            raise KeyError(f'InMemoryRegistry does not know of {err_name}')
        return self.files[full_name]

    def contents(self, name: str, ext: str | None = None):
        raw = self.contents_bytes(name, ext)
        try:
            return raw.decode('utf-8')
        except UnicodeDecodeError as error:
            full = name if ext is None else name + ext
            raise RuntimeError(f'{full} in registry {self.name!r} is not UTF-8 text; '
                               'use contents_bytes or path to read it') from error

    @property
    def root(self) -> Path:
        """Directory the entries occupy once written out.

        Content-addressed, so repeated translations and concurrent processes
        converge on the same directory.
        """
        digest = hashlib.sha256()
        for key in sorted(self.files):
            digest.update(key.encode('utf-8'))
            digest.update(hashlib.sha256(self.files[key]).digest())
        return self._cache_root() / self.name / digest.hexdigest()[:16]

    @staticmethod
    @cache
    def _cache_root() -> Path:
        base = Path(pooch.os_cache('mccodeantlr')) / 'in-memory'
        try:
            base.mkdir(parents=True, exist_ok=True)
            return base
        except OSError:
            from tempfile import mkdtemp
            return Path(mkdtemp(prefix='mccodeantlr-in-memory-'))

    def _ensure_materialized(self, key: str) -> Path:
        """Write the one entry to disk so it can be opened by path."""
        target = self.root / key
        if key in self._materialized:
            return target
        payload = self.files[key]
        if not (target.exists() and target.read_bytes() == payload):
            from os import getpid
            target.parent.mkdir(parents=True, exist_ok=True)
            # Write-then-rename so a concurrent reader never sees a partial file.
            tmp = target.with_name(f'{target.name}.{getpid()}.tmp')
            tmp.write_bytes(payload)
            tmp.replace(target)
            self._materialized.add(key)
        return target

    def path(self, name: str, ext: str | None = None) -> Path:
        full_name = self.fullname(name, ext=ext)
        if full_name is None:
            err_name = name if ext is None else name + ext
            raise KeyError(f'InMemoryRegistry does not know of {err_name!r}')
        return self._ensure_materialized(full_name)

    def to_file(self, output, wrapper):
        print(
            wrapper.line('InMemoryRegistry:', [self.name, f'({len(self.files)} files)']),
            file=output
        )

    def __eq__(self, other):
        if not isinstance(other, InMemoryRegistry):
            return False
        return self.name == other.name and self.files == other.files

    def __hash__(self):
        return hash(
            (self.name, tuple(sorted(
                 (k, hashlib.sha256(v).hexdigest()) for k, v in self.files.items()
            )))
        )


def ordered_registries(registries: list[Registry]):
    """Sort the registries by their priority"""
    return sorted(registries, key=lambda x: x.priority, reverse=True)


def origin_label(reg) -> str:
    """Short, path-free label for which registry resolved a name.

    'local:<name>' for a LocalRegistry -- reg.name is a user/CLI-chosen
    identifier (e.g. a '-I' directory stem), never a filesystem path, so this
    can safely travel inside a serialized artifact without leaking where on
    disk a file lives. Anything else (remote registries) is labeled
    'remote:<name>'. Shared by io.portable's dependency-file embedding and
    Reader.add_component's per-Comp provenance.
    """
    return f'{"local" if isinstance(reg, LocalRegistry) else "remote"}:{reg.name}'


def resolve_from_registries(registries, name: str, action, ext: str = None, strict: bool = False):
    """Apply *action* to the first registry that can actually resolve *name*.

    ``known()`` is a claim, not a guarantee: a registry may answer truthfully and
    still fail to produce the file -- ambiguous candidates it cannot choose
    between, an unreadable file, a network error on a remote. Treating the first
    claim as binding lets one such registry abort a lookup that a later registry
    would have satisfied. Try each in turn instead, and if none succeed report
    every failure rather than a bare "not found".
    """
    registries = list(registries or [])
    problems = []
    for reg in registries:
        if not reg.known(name, ext, strict=strict):
            continue
        try:
            return action(reg)
        except Exception as error:
            logger.warning(f'Registry {reg.name!r} knows of {name} but could not provide '
                           f'it ({error}); trying the next registry')
            problems.append(f'  {reg.name}: {error}')
    names = [reg.name for reg in registries]
    msg = "registry " + names[0] if len(names) == 1 else 'registries: ' + ','.join(names)
    if problems:
        raise RuntimeError(f'{name} not found in {msg}; every registry that knew of it '
                           'failed to provide it:\n' + '\n'.join(problems))
    raise RuntimeError(f'{name} not found in {msg}')


def registries_match(registry: Registry, spec):
    if isinstance(spec, Registry):
        return registry == spec
    parts = spec.split()
    if not parts:
        return False
    path = Path(parts[1] if len(parts) == 2 else parts[0])
    if path.exists() and registry.root == path.resolve():
        return True
    url = parts[1] if len(parts) >= 2 else parts[0]
    if registry.pooch is not None and registry.pooch.base_url == url:
        return True
    return False


_DEFAULT_REGISTRY_FILE = 'pooch-registry.txt'


def _parse_gitref_spec(spec: str):
    """Parse compact git-reference registry specs into (name, url, version, registry_file).

    Recognised formats
    ------------------
    ``git+{url}@{version}``
        pip-style; ``{url}`` may end with ``.git``.

    ``git+{url}@{version}#{registry-file}``
        As above, with an explicit pooch registry file name.

    ``{owner}/{repo}@{version}``
        GitHub-Actions-style short form; expands to
        ``https://github.com/{owner}/{repo}``.

    ``{owner}/{repo}@{version}#{registry-file}``
        As above, with an explicit pooch registry file name.

    The registry file defaults to ``pooch-registry.txt`` when omitted.
    The registry name is derived from the last path component of the URL
    (stripping a trailing ``.git`` suffix).

    Returns ``None`` when *spec* does not match any of these patterns.
    """
    if ' ' in spec:
        return None  # existing space-separated formats handle these

    if spec.startswith('git+'):
        # git+{url}@{version}[#{registry-file}]
        rest = spec[4:]
        if '@' not in rest:
            return None
        url_part, version_part = rest.rsplit('@', 1)
        url = url_part.rstrip('/')
        if url.endswith('.git'):
            url = url[:-4]
        if '#' in version_part:
            version, registry_file = version_part.split('#', 1)
        else:
            version, registry_file = version_part, _DEFAULT_REGISTRY_FILE
        name = url.rstrip('/').split('/')[-1]
        return name, url, version, registry_file

    # {owner}/{repo}@{version}[#{registry-file}]
    # Guard: exactly one '/', no leading '/', '@' present, no existing local path
    if '@' in spec:
        at_idx = spec.index('@')
        repo_part = spec[:at_idx]
        version_part = spec[at_idx + 1:]
        if (
            repo_part.count('/') == 1
            and not repo_part.startswith('/')
            and not Path(spec).exists()
        ):
            owner, repo = repo_part.split('/')
            url = f'https://github.com/{owner}/{repo}'
            if '#' in version_part:
                version, registry_file = version_part.split('#', 1)
            else:
                version, registry_file = version_part, _DEFAULT_REGISTRY_FILE
            return repo, url, version, registry_file

    return None


def registry_from_specification(spec: str):
    """Construct a Local or Remote Registry instance from a specification string

    Expected specifications are:

    1. ``{resolvable folder path}``
    2. ``{name} {resolvable folder path}`` or ``{name} {resolvable folder path} non-recursive``
    3. ``{name} {resolvable url} {resolvable file path}``
    4. ``{name} {resolvable url} {version} {registry file name}``
    5. ``git+{url}@{version}`` or ``git+{url}@{version}#{registry-file}``
    6. ``{owner}/{repo}@{version}`` or ``{owner}/{repo}@{version}#{registry-file}``

    The first two variants make a LocalRegistry, which searches the provided directory for files.
    The optional trailing ``non-recursive`` token restricts the search to the files directly in
    that directory, as used for the working directory; without it the whole tree is searched.
    The third makes a ModuleRemoteRegistry using pooch. The resolvable file path should point at a Pooch registry file.
    The fourth makes a GitHubRegistry, which uses the specific folder structure of GitHub.
    Formats 5 and 6 are compact git-reference forms that also produce a GitHubRegistry.
    Format 6 expands ``{owner}/{repo}`` to ``https://github.com/{owner}/{repo}``.
    For formats 5 and 6 the registry file defaults to ``pooch-registry.txt`` when
    the ``#{registry-file}`` fragment is omitted.
    """
    if isinstance(spec, Registry):
        return spec

    # Formats 5 & 6: compact git-reference specs (no spaces, contain '@')
    parsed = _parse_gitref_spec(spec)
    if parsed is not None:
        name, url, version, registry_file = parsed
        return GitHubRegistry(name, url, version, registry_file)

    parts = spec.split()
    if len(parts) == 0:
        return None
    elif len(parts) == 1:
        p1, p2, p3, p4, p5 = parts[0], parts[0], None, None, None
    elif len(parts) < 4:
        p1, p2, p3, p4, p5 = parts[0], parts[1], None if len(parts) < 3 else parts[2], None, None
    else:
        p1, p2, p3, p4 = parts[0], parts[1], parts[2], parts[3]
        p5 = parts[4] if len(parts) >= 5 else None
    # convert string literals to strings:
    p1 = p1[1:-1] if p1.startswith('"') and p1.endswith('"') else p1
    p2 = p2[1:-1] if p2.startswith('"') and p2.endswith('"') else p2
    p3 = p3[1:-1] if p3 is not None and p3.startswith('"') and p3.endswith('"') else p3
    p4 = p4[1:-1] if p4 is not None and p4.startswith('"') and p4.endswith('"') else p4
    p5 = p5[1:-1] if p5 is not None and p5.startswith('"') and p5.endswith('"') else p5

    if Path(p2).exists() and Path(p2).is_dir():
        return LocalRegistry(p1, str(Path(p2).resolve()), recursive=p3)

    # (simple) URL validation:
    if not simple_url_validator(p2, file_ok=True):
        return None

    if p3 is not None and Path(p3).exists() and Path(p3).is_file():
        return ModuleRemoteRegistry(p1, p2, Path(p3).resolve().as_posix())

    if p4 is not None:
        return GitHubRegistry(p1, p2, p3, p4, registry=p5)

    return None


def registries_from_instr_header(source: str) -> list[Registry]:
    """Extract Registry objects from the instrument header block comment.

    Looks for the leading ``/* … */`` block comment written by
    :meth:`Instr.to_file` and parses every ``Registry: <spec>`` line using
    :func:`registry_from_specification`.  Lines whose path no longer exists
    (e.g. a :class:`LocalRegistry` saved on another machine) are silently
    skipped.

    Parameters
    ----------
    source:
        Raw text of the ``.instr`` file (or any string that may start with
        the instrument header comment).

    Returns
    -------
    list of :class:`Registry`
        Reconstructed registries in the order they appear in the header.
    """
    source = source.lstrip()
    if not source.startswith('/*'):
        return []
    end = source.find('*/')
    if end == -1:
        return []
    comment = source[2:end]

    _PREFIX = 'Registry:'
    registries: list[Registry] = []
    seen_names: set[str] = set()
    for line in comment.splitlines():
        line = line.strip()
        if not line.startswith(_PREFIX):
            continue
        spec = line[len(_PREFIX):].strip()
        if not spec:
            continue
        try:
            reg = registry_from_specification(spec)
        except Exception:
            reg = None
        if reg is not None and reg.name not in seen_names:
            seen_names.add(reg.name)
            registries.append(reg)
    return screen_deserialized_registries(registries, 'an instrument header comment')


REGISTRY_PRIORITY_LOWEST=-10
REGISTRY_PRIORITY_LOW=-5
REGISTRY_PRIORITY_MEDIUM=0
REGISTRY_PRIORITY_HIGH=5
REGISTRY_PRIORITY_HIGHEST=10


def _get_remote_repository_version_tags(url) -> list[Version] | None:
    import re
    from importlib.util import find_spec
    if find_spec('git'):
        import git
        g = git.cmd.Git()
        try:
            res = g.ls_remote(url, sort='-v:refname', tags=True)
            ex = re.compile(r'v\d+(?:\.\d+(?:\.\d+)?)?')
            keys = list(dict.fromkeys(ex.findall(res)))
            return [Version(key) for key in keys]
        except git.exc.GitCommandError:
            pass
    return None


# The remote tag list changes only when a new McCode version is released, but
# _get_remote_repository_version_tags costs a ~0.3-0.5s `git ls-remote` network
# round-trip -- paid once per *process*, i.e. on every CLI translation. Persist
# it on disk (same best-effort ~/.cache/mccodeantlr/ convention as the typedefs
# and component caches) with a TTL so new releases are still picked up.
_REMOTE_TAGS_TTL_SECONDS = 24 * 60 * 60


def _remote_tags_cache_file(url: str) -> Path | None:
    try:
        d = Path(pooch.os_cache('mccodeantlr/remote-tags'))
        d.mkdir(parents=True, exist_ok=True)
        return d / f'{hashlib.sha256(url.encode()).hexdigest()[:16]}.json'
    except Exception:
        return None


def _cached_remote_repository_version_tags(url: str, force_refresh: bool = False) -> list[Version] | None:
    import json
    import os
    from time import time
    cache_file = _remote_tags_cache_file(url)
    entry = None
    if cache_file is not None and cache_file.exists():
        try:
            with open(cache_file, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
            if loaded.get('url') == url:
                entry = loaded
        except Exception:
            pass  # corrupt cache entry -- fall through to the network
    if entry is not None and not force_refresh and time() - entry.get('time', 0) < _REMOTE_TAGS_TTL_SECONDS:
        return [Version(v) for v in entry['tags']]
    tags = _get_remote_repository_version_tags(url)
    if tags is None:
        # Offline (or git unavailable): a stale cache entry beats nothing.
        return [Version(v) for v in entry['tags']] if entry is not None else None
    if cache_file is not None:
        try:
            tmp_file = cache_file.with_suffix(f'.json.tmp{os.getpid()}')
            with open(tmp_file, 'w', encoding='utf-8') as f:
                json.dump({'url': url, 'time': time(), 'tags': [str(t) for t in tags]}, f)
            tmp_file.replace(cache_file)  # atomic on POSIX -- safe under concurrent writers
        except OSError:
            pass  # best-effort persistence
    return tags


def _get_local_version_tags() -> list[Version]:
    from packaging.version import Version, InvalidVersion
    cache_path = pooch.os_cache(f'mccodeantlr/libc')
    versions = []
    for obj in cache_path.glob('v*'):
        if obj.is_dir():
            try:
                versions.append(Version(obj.name))
            except InvalidVersion:
                pass
    return list(sorted(versions, reverse=True))


@cache
def _source_registry_tag() -> tuple[str, str, Version]:
    """Resolve (source_url, registry_url, tag) from config, cached per process.

    The resolved tag is stable for the lifetime of the process: a restart is
    required to pick up a newly released McCode version.  Caching avoids a
    ~300 ms ``git ls-remote`` network round-trip on every
    ``ensure_registries()`` call.  This also allows offline use once the tag
    has been resolved at least once.
    """
    from mccode_antlr.config import config
    requested_tag = config['mccode_pooch']['tag'].as_str_expanded()
    registry_url = config['mccode_pooch']['registry'].as_str_expanded()
    source_url = config['mccode_pooch']['source'].as_str_expanded()

    known_versions = _cached_remote_repository_version_tags(registry_url)
    if known_versions is None:
        known_versions = _get_local_version_tags()
    if requested_tag.lower() == 'latest':
        requested_tag = f'v{known_versions[0]}'
    elif Version(requested_tag) not in known_versions:
        # The cached tag list may simply be stale (e.g. a just-released tag was
        # pinned in config) -- force one live lookup before declaring it missing.
        known_versions = _cached_remote_repository_version_tags(registry_url, force_refresh=True) or known_versions
        if Version(requested_tag) not in known_versions:
            raise RuntimeError(f"The specified version tag, {requested_tag}, is not available in {registry_url}")
    return source_url, registry_url, Version(requested_tag)


def mccode_registry_version() -> Version:
    return _source_registry_tag()[2]


def mccode_registry_url_tag() -> tuple[str, str]:
    src, _, version = _source_registry_tag()
    return src, f'v{version}'


def _mccode_pooch_registries(names: list[str]):
    src, reg, tag = _source_registry_tag()

    def make_registry(name):
        return GitHubRegistry(name, src, f'v{tag}', registry=reg, priority=REGISTRY_PRIORITY_LOWEST)

    return [make_registry(n) for n in names]


def _local_reg(path: Path, priority: int = REGISTRY_PRIORITY_HIGHEST):
    return LocalRegistry(path.stem, path.as_posix(), priority=priority)


def collect_local_registries(
        flavor: Flavor,
        specified: list[Path] | None = None
):
    """Common collection of registries from allowed sources

    Parameters
    ----------
    flavor : mccode_pooch.Flavor
        one of Flavor.MCSTAS', Flavor.MCXTRACE
    specified: list[Path] | None
        optional list of paths specified on the command line as -I/--search-dir argument

    Returns
    -------
    A list of repositories combining required registries and inputs values
    """

    registries = default_registries(flavor)

    if specified is not None and len(specified) > 0:
        registries.extend([_local_reg(d) for d in specified])

    # Not recursive: `mcstas` resolves a bare name against the working directory
    # itself and never descends into it, so neither do we. Searching the tree
    # makes an unrelated checkout below the working directory shadow -- and, when
    # it holds two differing copies of a name, break -- the real component
    # registries. Pass the directory via -I/--search-dir to search it as a tree.
    registries.append(LocalRegistry('working_directory', f'{Path().resolve()}', recursive=False))

    return registries


def default_registry_names(flavor: Flavor) -> list[str]:
    """For an enumerated flavor of McCode, return the named registries needed to build a working instrument"""
    return ['libc'] + ([str(flavor).lower()] if flavor in (Flavor.MCSTAS, Flavor.MCXTRACE) else [])


def default_registries(flavor: Flavor) -> list[Registry]:
    """Common collection of needed registries for components and libraries

    Parameters
    ----------
    flavor : mccode_antlr.Flavor
        one of Flavor.MCSTAS', Flavor.MCXTRACE

    Returns
    -------
    A list of repositories combining default component and library registries plus
    any paths specified in the space delimited environment variable
    ${MCCODEANTLR_${FLAVOR}__PATHS} where the double _ is imperative to
    indicate ${flavor}.paths in the config dictionary
    """
    from mccode_antlr.config import config
    r = _mccode_pooch_registries(default_registry_names(flavor))
    key = str(flavor).lower()
    if key not in config or 'paths' not in config[key]:
        return r

    v = [
        _local_reg(Path(p), REGISTRY_PRIORITY_HIGH)
        for p in config[key]['paths'].as_str_seq() if Path(p).is_dir()
    ]

    return r + v


def codegen_registries() -> list[Registry]:
    """
    Return the registry of files used to produce the McCode compiled code generator
    """
    return _mccode_pooch_registries(['codegen'])


def _registry_signature(reg: Registry) -> dict[str, str | None]:
    signature: dict[str, str | None] = {
        'type': type(reg).__name__,
        'name': reg.name,
        'version': reg.version,
    }
    if isinstance(reg, LocalRegistry):
        signature['root'] = reg.root.as_posix()
    else:
        signature['url'] = getattr(reg, 'url', None)
        signature['filename'] = getattr(reg, 'filename', None)
        if isinstance(reg, GitHubRegistry):
            signature['registry'] = reg.registry
    return signature


def ensure_registries(flavor: Flavor, have: list[Registry] | None):
    needed = default_registries(flavor)
    if have is None or len(have) == 0:
        return needed

    merged: dict[str, Registry] = {}
    order: list[str] = []
    for reg in needed + have:
        existing = merged.get(reg.name)
        if existing is None:
            merged[reg.name] = reg
            order.append(reg.name)
            continue

        existing_sig = _registry_signature(existing)
        new_sig = _registry_signature(reg)
        if existing_sig != new_sig:
            logger.warning(
                f"Registry {reg.name!r} was specified more than once; using the file entry "
                f"{new_sig} instead of the configured entry {existing_sig}."
            )
        merged[reg.name] = reg

    return [merged[name] for name in order]


def trust_local_registries() -> bool:
    """Configuration for whether a serialized LocalRegistry artifact can be used"""
    from mccode_antlr.config import config
    key = config['serialization']['trust_local_registries']
    return bool(key.get()) if key.exists() else False


def screen_deserialized_registries(registries, origin: str):
    """Drop LocalRegistry entries reconstructed from a serialized instrument.

    A LocalRegistry records a directory path, which describes the filesystem of
    whoever saved the instrument. Nothing about a serialized instrument establishes
    where it came from, so the default is to ignore these and let the loading
    environment supply its own search directories.

    Remote registries are unaffected: they are content-addressed through pooch and
    carry no local path.
    """
    if trust_local_registries():
        return list(registries)
    kept, dropped = [], []
    for reg in registries:
        (dropped if isinstance(reg, LocalRegistry) else kept).append(reg)
    for reg in dropped:
        # Lead with the root: `-I .` yields a registry whose name is '', so the
        # name alone would not tell anyone which directory went missing.
        logger.warning(
            f'Ignoring search directory {reg.root.as_posix()!r} (registry {reg.name!r}) '
            f'restored from {origin}: local search directories from serialized '
            'instruments are not trusted. Pass the directory with -I/--search-dir if '
            'you want it, or set serialization.trust_local_registries=true '
            '(--trust-local-registries) to restore the previous behaviour.'
        )
    return kept


def with_local_registries(instrument, flavor: Flavor, specified=None):
    """Give a deserialized instrument the loading environment's search directories.

    An instrument read from a serialized artifact arrives without usable local
    registries -- either it never had any, or screen_deserialized_registries()
    dropped them. Without this, -I/--search-dir and the configured component
    directories would silently not apply to a .json input.

    Registries already on the instrument win: a name that is present is left
    alone, so an explicitly trusted local registry is not displaced.
    """
    have = {reg.name for reg in instrument.registries}
    extra = [reg for reg in collect_local_registries(flavor, specified)
             if isinstance(reg, LocalRegistry) and reg.name not in have]
    if extra:
        instrument.registries = tuple(extra) + tuple(instrument.registries)
    return instrument
