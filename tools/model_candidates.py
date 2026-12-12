"""Candidate storage, review, and paired production changes."""
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CANDIDATES = ROOT / 'tools/build/candidates'
MODELS = ROOT / 'vision/models'
CLASSES_JSON = ROOT / 'vision/classes.json'
COMPETITION_LOCK = Path('/tmp/is_competition.lock')
CLASSES = 'classes.json'
ACTIVE = 'ACTIVE.json'
RESTART = '运行 ./is.sh restart 或在执行页点「一键重启」'


class CandidateError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def now():
    return dt.datetime.now().astimezone().isoformat(timespec='seconds')


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.write('\n')
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def digest(path):
    with path.open('rb') as stream:
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
        return h.hexdigest()


def require_write():
    if COMPETITION_LOCK.exists():
        raise CandidateError(409, '比赛锁存在，设置只读')


@contextlib.contextmanager
def _lock(name, *, blocking=False):
    root = Path(CANDIDATES)
    root.mkdir(parents=True, exist_ok=True)
    with (root / name).open('a+b') as stream:
        try:
            if os.name == 'nt':
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except OSError as exc:
            raise CandidateError(409, '已有模型任务在运行') from exc
        yield


@contextlib.contextmanager
def mutation():
    """Serialize wizard writes across the CLI, HTTP server and job process."""
    require_write()
    with _lock('.mutation.lock'):
        require_write()
        yield


@contextlib.contextmanager
def production_lock(classes_json=None):
    """Lock the stable parent directory without writing on Linux service startup."""
    if os.name == 'nt':
        with _lock('.production.lock', blocking=True):
            yield
        return
    import fcntl
    fd = os.open(Path(classes_json or CLASSES_JSON).parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def unfinished_transaction(models_dir=None):
    return (Path(models_dir or MODELS) / '.staging' / 'transaction.json').is_file()


def candidate(cid):
    if not isinstance(cid, str) or not re.fullmatch('[a-f0-9]{8}', cid):
        raise CandidateError(400, '候选 ID 必须为 8 位十六进制')
    path = Path(CANDIDATES) / cid
    if path.is_symlink() or not path.is_dir():
        raise CandidateError(404, '候选不存在')
    return path


def live_classes(path=None):
    path = Path(path or CLASSES_JSON)
    return read(path) if path.exists() else {'classes': []}


def proposal(names, defaults):
    live = live_classes()
    old = {e.get('name', e['id']): e for e in live['classes']}
    return {**live, 'classes': [
        {'shape_cn': None, 'height_mm': None, 'thin_wall': False,
         **defaults.get(name, {}), **old.get(name, {}), 'id': i, 'name': name}
        for i, name in enumerate(names)]}


def validate_classes(rows, names):
    if not isinstance(rows, list) or len(rows) != len(names):
        raise CandidateError(400, '类别数必须与模型一致')
    for i, (row, name) in enumerate(zip(rows, names)):
        if (not isinstance(row, dict) or type(row.get('id')) is not int
                or row['id'] != i or row.get('name') != name):
            raise CandidateError(400, 'id 必须连续，name 必须与模型类别顺序一致')
        shape, height = row.get('shape_cn'), row.get('height_mm')
        if not isinstance(shape, str) or not shape.strip():
            raise CandidateError(400, f'{name}: shape_cn 不能为空')
        if type(height) not in (int, float) or not 0 < height < math.inf:
            raise CandidateError(400, f'{name}: height_mm 必须是正数')
        if type(row.get('thin_wall')) is not bool:
            raise CandidateError(400, f'{name}: thin_wall 必须是布尔值')


def difference(proposed):
    old = {r.get('name', r['id']): r for r in live_classes()['classes']}
    new = {r['name']: r for r in proposed['classes']}
    return {'added': [name for name in new if name not in old],
            'removed': [name for name in old if name not in new],
            'changed': {name: {k: {'before': old[name].get(k), 'after': row.get(k)}
                                for k in sorted(old[name].keys() | row.keys())
                                if old[name].get(k) != row.get(k)}
                        for name, row in new.items() if name in old and row != old[name]}}


def transition(state, stage, **extra):
    return {**state, **extra, 'stage': stage,
            'history': state.get('history', []) + [{'stage': stage, 'at': now()}]}


def create_candidate(cid, onnx, binary, meta, report, defaults, passed=True):
    with mutation():
        dest = Path(CANDIDATES) / cid
        if dest.exists():
            raise CandidateError(409, f'候选 {cid} 已存在，请先删除旧候选或继续审批')
        with tempfile.TemporaryDirectory(prefix='.build-', dir=dest.parent) as t:
            stage = Path(t) / 'candidate'
            stage.mkdir()
            shutil.copyfile(onnx, stage / 'model.onnx')
            if binary:
                shutil.copyfile(binary, stage / 'model.bin')
            write(stage / 'meta.json', meta)
            write(stage / 'report.json', {**report, 'created_at': now(), 'board_validation': 'not_run'})
            write(stage / 'classes.proposed.json', proposal(meta['names'], defaults))
            write(stage / 'state.json', transition({}, 'converted' if passed else 'rejected'))
            require_write()
            os.replace(stage, dest)
    return dest


def summaries():
    result = []
    for path in sorted(Path(CANDIDATES).glob('????????')):
        if not re.fullmatch('[a-f0-9]{8}', path.name) or path.is_symlink() or not path.is_dir():
            continue
        try:
            meta, report, state = (read(path / f) for f in ('meta.json', 'report.json', 'state.json'))
        except FileNotFoundError:
            continue
        result.append({'id': path.name, 'class_count': len(meta['names']), 'stage': state['stage'],
                       'has_bin': (path / 'model.bin').is_file(), **report})
    return sorted(result, key=lambda r: r['created_at'], reverse=True)


def details(cid):
    path = candidate(cid)
    data = read(path / 'classes.proposed.json')
    diff = difference(data)
    revision = hashlib.sha256(json.dumps([data, diff], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {'classes': data['classes'], 'diff': diff, 'revision': revision, 'state': read(path / 'state.json')}


def review(cid, rows=None, *, approve=False, reviewer='本地操作员', revision=None):
    with mutation():
        path = candidate(cid)
        data = read(path / 'classes.proposed.json')
        state = read(path / 'state.json')
        if state['stage'] not in ('converted', 'approved', 'validated'):
            raise CandidateError(409, '当前候选状态不可审批或修改')
        if revision is not None and details(cid)['revision'] != revision:
            raise CandidateError(409, '类别差异已更新，请刷新并重新核对')
        if approve:
            validate_classes(data['classes'], read(path / 'meta.json')['names'])
            next_state = transition(state, 'approved', approved_by=reviewer, approved_at=now(),
                                    approved_sha=digest(path / 'classes.proposed.json'),
                                    approved_live_sha=digest(Path(CLASSES_JSON)) if Path(CLASSES_JSON).exists() else None,
                                    validated_files=None)
        else:
            validate_classes(rows, read(path / 'meta.json')['names'])
            preserved = ('id', 'name', 'shape_cn', 'height_mm', 'thin_wall')
            data['classes'] = [{**old, **{k: row[k] for k in preserved}}
                               for old, row in zip(data['classes'], rows)]
            next_state = transition(state, 'converted', approved_by=None, approved_at=None,
                                    approved_sha=None, validated_files=None)
        # Invalidate old validation before writing edited data or a fresh approval.
        write(path / 'state.json', next_state)
        if not approve:
            write(path / 'classes.proposed.json', data)
        report = read(path / 'report.json')
        write(path / 'report.json', {**report, 'board_validation': 'not_run',
                                    'consistency': None, 'performance': None, 'regression': None})
        return details(cid)


def delete(cid):
    with mutation():
        if unfinished_transaction():
            raise CandidateError(409, '请先恢复未完成事务的备份')
        path = candidate(cid)
        if read(path / 'state.json')['stage'] == 'promoted':
            raise CandidateError(409, '已上线的候选保留作审计')
        with tempfile.TemporaryDirectory(prefix='.deleted-', dir=path.parent) as temp:
            os.replace(path, Path(temp) / path.name)


def fingerprint(path):
    return {f: digest(path / f) for f in ('model.bin', 'model.onnx', 'meta.json', 'classes.proposed.json')}


def _production(models, classes):
    files = {p.name: p for p in models.iterdir() if p.is_file() and not p.name.startswith('.')
             and p.suffix.lower() in ('.bin', '.onnx', '.json')} if models.exists() else {}
    return {**files, CLASSES: classes}


def _backup(models, classes):
    root = models / 'old'
    root.mkdir(parents=True, exist_ok=True)
    prefix = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    dest = root / prefix
    for i in range(1, 1000):
        if not dest.exists():
            break
        dest = root / f'{prefix}-{i:03d}'
    with tempfile.TemporaryDirectory(prefix='.backup-', dir=root) as temp:
        snapshot = Path(temp) / 'snapshot'
        snapshot.mkdir()
        hashes = {}
        for name, src in _production(models, classes).items():
            if src.exists():
                dst = snapshot / name
                shutil.copy2(src, dst)
                hashes[name] = digest(dst)
        write(snapshot / 'backup_manifest.json', {'created_at': now(), 'files': hashes})
        os.replace(snapshot, dest)
    return dest


def _backup_files(path):
    files = {}
    for name, sha in read(path / 'backup_manifest.json')['files'].items():
        if (name != Path(name).name or '\\' in name or name.startswith('.')
                or Path(name).suffix.lower() not in ('.bin', '.onnx', '.json')):
            raise CandidateError(409, '备份清单包含无效文件名')
        p = path / name
        if p.is_symlink() or not p.is_file() or digest(p) != sha:
            raise CandidateError(409, f'备份文件校验失败: {name}')
        files[name] = p
    return files


def backups(models_dir=None):
    root = Path(models_dir or MODELS) / 'old'
    return [{'id': p.parent.name, **read(p)} for p in sorted(root.glob('*/backup_manifest.json'), reverse=True)]


def _install(files, models, classes, backup, candidate_before=None):
    """Stage both sides of the transaction before changing production files."""
    staging = models / '.staging'
    staging.mkdir(exist_ok=True)
    journal = staging / 'transaction.json'
    if journal.exists():
        raise CandidateError(409, '存在未恢复的模型事务，请用对应备份恢复')
    with tempfile.TemporaryDirectory(dir=staging) as tmp:
        tmp = Path(tmp)
        target = _production(models, classes)
        order = [n for n in sorted(files.keys() | target.keys()) if n not in (CLASSES, ACTIVE)]
        order += [CLASSES, ACTIVE]
        originals = _backup_files(backup)
        for folder, data in (('new', files), ('old', originals)):
            (tmp / folder).mkdir()
            for name, path in data.items():
                shutil.copy2(path, tmp / folder / name)
        require_write()
        transaction = {'backup_id': backup.name, 'candidate_before': candidate_before}
        write(journal, transaction)
        touched = []
        try:
            for name in order:
                dest = classes if name == CLASSES else models / name
                require_write()
                if name in files:
                    os.replace(tmp / 'new' / name, dest)
                else:
                    dest.unlink(missing_ok=True)
                touched.append(name)
            if candidate_before:
                cid, state = candidate_before
                write(candidate(cid) / 'state.json', transition(state, 'promoted'))
            journal.unlink()
        except BaseException:
            for name in reversed(touched):
                dest = classes if name == CLASSES else models / name
                if name in originals:
                    os.replace(tmp / 'old' / name, dest)
                else:
                    dest.unlink(missing_ok=True)
            _restore_candidate_state(transaction)
            journal.unlink(missing_ok=True)
            raise


def _restore_candidate_state(transaction):
    if transaction.get('candidate_before'):
        cid, state = transaction['candidate_before']
        write(candidate(cid) / 'state.json', state)


def promote_candidate(cand_dir, *, models_dir=None, classes_json=None, force=False):
    cand = Path(cand_dir)
    models, classes = Path(models_dir or MODELS), Path(classes_json or CLASSES_JSON)
    with mutation(), production_lock(classes):
        state = read(cand / 'state.json')
        if state['stage'] != 'validated':
            raise CandidateError(409, '请先完成类别审批与板端验证')
        if not state.get('approved_by') or not state.get('approved_at'):
            raise CandidateError(409, '缺少类别审批')
        if state.get('approved_live_sha') != (digest(classes) if classes.exists() else None):
            raise CandidateError(409, '现役类别已变化，请重新核对差异并审批')
        data, meta, report = (read(cand / n) for n in ('classes.proposed.json', 'meta.json', 'report.json'))
        validate_classes(data['classes'], meta['names'])
        if (state.get('approved_sha') != digest(cand / 'classes.proposed.json')
                or not (cand / 'model.bin').is_file()
                or report.get('board_validation') != 'passed'
                or state.get('validated_files') != fingerprint(cand)
                or state.get('validated_report_sha') != digest(cand / 'report.json')):
            raise CandidateError(409, '候选内容已变更或缺少实测记录，请重新审批和验证')
        from tools import convert_model as cm
        from tools.model_dataset import REGRESSION_SCHEMA_VERSION, regression_failure, regression_passes
        gate = cm.load_gate_cfg()
        regression = report.get('regression')
        if not regression_passes(regression, gate):
            raise CandidateError(409, regression_failure(regression, gate))
        if regression.get('schema_version') != REGRESSION_SCHEMA_VERSION:
            raise CandidateError(409, '回归报告版本已变更，请重新运行板端验证')
        backup = _backup(models, classes)
        with tempfile.TemporaryDirectory(dir=models / 'old') as t:
            active = Path(t) / ACTIVE
            write(active, {'id': cand.name, 'sha256': digest(cand / 'model.bin'),
                           'promoted_at': now(), 'backup_id': backup.name,
                           'bin': 'model.bin', 'onnx': 'model.onnx'})
            _install({'model.bin': cand / 'model.bin', 'model.onnx': cand / 'model.onnx',
                      'model.json': cand / 'meta.json', CLASSES: cand / 'classes.proposed.json',
                      ACTIVE: active}, models, classes, backup, candidate_before=(cand.name, state))
    return {'backup_id': backup.name, 'restart_hint': RESTART}


def rollback(backup_id, *, models_dir=None, classes_json=None):
    if not isinstance(backup_id, str) or not re.fullmatch(r'\d{8}-\d{6}(-\d{3})?', backup_id):
        raise CandidateError(400, '备份 ID 无效')
    models, classes = Path(models_dir or MODELS), Path(classes_json or CLASSES_JSON)
    with mutation(), production_lock(classes):
        source = models / 'old' / backup_id
        if source.is_symlink() or not (source / 'backup_manifest.json').is_file():
            raise CandidateError(404, '备份不存在')
        files = _backup_files(source)
        journal = models / '.staging' / 'transaction.json'
        if journal.exists():
            transaction = read(journal)
            if transaction['backup_id'] != backup_id:
                raise CandidateError(409, '必须先恢复未完成事务的备份')
            # Recover to the last complete pair, retaining the journal on failure.
            _recover_transaction(files, models, classes, journal, transaction)
            return {'backup_id': backup_id, 'restart_hint': RESTART}
        backup = _backup(models, classes)
        _install(files, models, classes, backup)
    return {'backup_id': backup.name, 'restart_hint': RESTART}


def _recover_transaction(files, models, classes, journal, transaction):
    with tempfile.TemporaryDirectory(dir=journal.parent) as t:
        temp = Path(t)
        for name, src in files.items():
            shutil.copy2(src, temp / name)
        for name in sorted(files.keys() | _production(models, classes).keys()):
            require_write()
            dst = classes if name == CLASSES else models / name
            if name in files:
                os.replace(temp / name, dst)
            else:
                dst.unlink(missing_ok=True)
        _restore_candidate_state(transaction)
        journal.unlink()
