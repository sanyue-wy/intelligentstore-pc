"""Validate external candidate packages before admitting them to the wizard."""
import ast
import math
from pathlib import Path
import shutil
import stat
import tempfile
import zipfile

from tools import convert_model as cm, model_candidates as store

REQUIRED = {'model.bin', 'model.onnx', 'meta.json'}
LIMITS = {'model.bin': 512 << 20, 'model.onnx': 512 << 20,
          'meta.json': 1 << 20, 'report.json': 2 << 20}
MAX_ZIP = sum(LIMITS.values()) + (1 << 20)
HEADS = {f'{kind}_s{stride}' for kind in ('cls', 'bbox') for stride in (8, 16, 32)}


def verify_onnx(path, names, imgsz):
    import onnx

    model = onnx.load(str(path), load_external_data=False)

    def messages(message):
        yield message
        for field, value in message.ListFields():
            if field.type == field.TYPE_MESSAGE:
                repeated = (field.is_repeated if hasattr(field, 'is_repeated')
                            else field.label == field.LABEL_REPEATED)
                for child in value if repeated else (value,):
                    yield from messages(child)

    if any(isinstance(item, onnx.TensorProto) and (item.external_data or item.data_location)
           for item in messages(model)):
        raise ValueError('ONNX 必须自包含，不能引用外部权重')
    onnx.checker.check_model(model)
    props = {p.key: p.value for p in model.metadata_props}
    if 'names' in props:
        embedded = ast.literal_eval(props['names'])
        if isinstance(embedded, dict):
            embedded = [embedded[i] for i in range(len(embedded))]
        if list(embedded) != names:
            raise ValueError('meta.names 与 ONNX 内嵌类名或顺序不一致')
    h, w = imgsz
    expected = {f'{kind}_s{s}': [1, h // s, w // s, count]
                for s in (8, 16, 32) for kind, count in (('cls', len(names)), ('bbox', 64))}

    def shape(value):
        tensor = value.type.tensor_type
        if tensor.elem_type != onnx.TensorProto.FLOAT:
            raise ValueError(f'{value.name} 必须是 float 张量')
        return [d.dim_value for d in tensor.shape.dim]

    inputs, outputs = model.graph.input, model.graph.output
    if len(inputs) != 1 or shape(inputs[0]) != [1, 3, h, w]:
        raise ValueError('ONNX 输入与 meta.imgsz 不一致')
    if len(outputs) != 6 or {p.name: shape(p) for p in outputs} != expected:
        raise ValueError('ONNX 输出必须为与 meta.names 对应的六个 NHWC cls/bbox 头')


def import_candidate(archive):
    store.require_write()
    try:
        with tempfile.TemporaryDirectory(prefix='model-import-') as temp:
            root = Path(temp)
            with zipfile.ZipFile(archive) as zf:
                entries = zf.infolist()
                filenames = {e.filename for e in entries}
                if not REQUIRED <= filenames <= LIMITS.keys() or len(entries) != len(filenames):
                    raise ValueError('ZIP 只能包含根目录的 model.bin、model.onnx、meta.json 和可选 report.json')
                for entry in entries:
                    if (entry.orig_filename != entry.filename or entry.is_dir()
                            or stat.S_ISLNK(entry.external_attr >> 16)
                            or not 0 < entry.file_size <= LIMITS[entry.filename]):
                        raise ValueError(f'ZIP 文件类型或大小无效: {entry.filename}')
                    with zf.open(entry) as source, (root / entry.filename).open('xb') as target:
                        shutil.copyfileobj(source, target, 1 << 20)
            meta = store.read(root / 'meta.json')
            names, imgsz = meta['names'], meta['imgsz']
            if (not isinstance(names, list) or not names or len(names) == 64
                    or any(not isinstance(n, str) or not n.strip() or len(n) > 100 for n in names)
                    or len(set(names)) != len(names)):
                raise ValueError('meta.names 必须是有序且不重复的模型类名')
            if (not isinstance(imgsz, list) or len(imgsz) != 2
                    or any(type(d) is not int or not 32 <= d <= 4096 or d % 32 for d in imgsz)):
                raise ValueError('meta.imgsz 必须是两个 32 的倍数 [H,W]')
            verify_onnx(root / 'model.onnx', names, imgsz)
            full_sha = store.digest(root / 'model.bin')
            meta = {key: meta[key] for key in ('names', 'imgsz', 'source_sha256', 'source_pt', 'created') if key in meta}
            meta.update(layout='6head cls,bbox NHWC', input='nv12 (bin) / rgb float (onnx)',
                        imported_bin_sha256=full_sha)
            raw = store.read(root / 'report.json') if 'report.json' in filenames else {}
            if not isinstance(raw, dict):
                raise ValueError('report.json 必须是对象')
            raw_cosine = raw.get('cosine', {})
            if not isinstance(raw_cosine, dict):
                raise ValueError('report.cosine 必须是对象')
            cosine = {k: raw_cosine[k] for k in HEADS if k in raw_cosine}
            if any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1.0001
                   for v in cosine.values()):
                raise ValueError('report.cosine 包含无效数值')
            report = {'source': 'import', 'cosine': cosine,
                      'cosine_min': min(cosine.values()) if cosine else None,
                      'onnx_comparison': raw.get('onnx_comparison'), 'bpu_records': raw.get('bpu_records'),
                      'cpu_fallback': raw.get('cpu_fallback'), 'calibration_images': raw.get('calibration_images')}
            reasons = []
            if report['cosine_min'] is not None and report['cosine_min'] < cm.load_gate_cfg()['cosine_min']:
                reasons.append('外部余弦结果低于门禁')
            if report['cpu_fallback']:
                reasons.append('外部报告包含 CPU 回退')
            return store.create_candidate(full_sha[:8], root / 'model.onnx', root / 'model.bin',
                                          meta, {**report, 'gate_reasons': reasons}, cm.PURE_SHAPE_DEFAULTS,
                                          passed=not reasons)
    except store.CandidateError:
        raise
    except ImportError as exc:
        raise store.CandidateError(503, '导入需要安装 ONNX 校验依赖') from exc
    except Exception as exc:
        raise store.CandidateError(400, f'候选包校验失败: {exc}') from exc
