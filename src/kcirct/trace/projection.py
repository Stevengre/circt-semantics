"""将运行状态投影为一次静态结构和逐求值的有类型值；查询无需解析 Kore。"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .kore import (
    BITS,
    LIST,
    LIST_EMPTY,
    LIST_ITEM,
    MAP,
    MAP_EMPTY,
    MAP_ITEM,
    DecodedState,
    KoreReader,
    Term,
    _Node,
    bit_vector,
    canonical_digest,
    list_items,
    map_items,
    string_map,
    unwrap,
)
from .model import ArtifactRef, BitVector, Budget, CompletionEvidence, StopCode, TraceError

if TYPE_CHECKING:
    from collections.abc import Callable

    from pyk.kore.syntax import Pattern

    from .model import StateIndexEntry

_FORMAT = 'kcirct-trace-projection-v1'
_STATIC = ('connection', 'procedures', 'register', 'hw-instances', 'top-module', 'top-ins')
_DYNAMIC = ('signals', 'history', 'register-proc', 'sv-logs', 'clock', 'prog', 'setup', 'cmd', 'currents')
_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|/\*.*?\*/|//[^\n]*|Lbl\x27-LT-\x27[^{}\s()]*\x27-GT-\x27\{\}\(|[()]', re.S)
_SHA = re.compile(r'[0-9a-f]{64}')


def _bytes(value: Any) -> bytes:
    """使用稳定 JSON 表示，整数数值已在有类型编码中保存为字符串。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def _digest(value: Any) -> str:
    """计算有类型投影的内容摘要，不与源 Kore 工件身份混用。"""
    return hashlib.sha256(_bytes(value)).hexdigest()


def _invalid(message: str, **details: Any) -> TraceError:
    """统一投影协议错误。"""
    return TraceError(StopCode.INVALID_INPUT, message, **details)


def _json(data: bytes) -> dict[str, Any]:
    """拒绝重复字段和非有限数，避免覆盖损坏证据。"""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise _invalid('投影 JSON 含重复字段', key=key)
            result[key] = value
        return result

    def nonfinite(value: str) -> Any:
        raise _invalid('投影 JSON 含非有限数', value=value)

    try:
        value = json.loads(data, object_pairs_hook=pairs, parse_constant=nonfinite)
    except (ValueError, RecursionError) as error:
        raise _invalid('投影不是有效 JSON', error=str(error)) from error
    if not isinstance(value, dict) or value.get('format') != _FORMAT:
        raise TraceError(StopCode.UNSUPPORTED_SCHEMA, '不支持此状态投影格式')
    return value


def _term_pack(cells: dict[str, Term]) -> dict[str, Any]:
    """仅保存指定静态或辅助 cell 的扁平节点，绝不连带序列化共享 arena 其余部分。"""
    nodes: list[list[Any]] = []
    indices: dict[tuple[int, int], int] = {}
    roots = {}
    for name, root in cells.items():
        pending = [(root, False)]
        while pending:
            term, visited = pending.pop()
            key = (id(term.arena), term.index)
            if key in indices:
                continue
            if not visited:
                pending.append((term, True))
                pending.extend((child, False) for child in reversed(term.args))
                continue
            indices[key] = len(nodes)
            nodes.append(
                [
                    term.tag,
                    term.symbol,
                    list(term.sorts),
                    term.value,
                    [indices[(id(child.arena), child.index)] for child in term.args],
                ]
            )
        roots[name] = indices[(id(root.arena), root.index)]
    return {'nodes': nodes, 'roots': roots}


def _term_unpack(value: Any, budget: Budget) -> dict[str, Term]:
    """加载静态类型/属性适配节点；检查后序索引、大小和深度，不使用 KoreParser。"""
    if not isinstance(value, dict) or set(value) != {'nodes', 'roots'}:
        raise _invalid('静态节点编码缺少 nodes/roots')
    raw_nodes, roots = value['nodes'], value['roots']
    if not isinstance(raw_nodes, list) or not isinstance(roots, dict):
        raise _invalid('静态节点编码类型错误')
    if len(raw_nodes) > budget.max_ast_nodes:
        raise TraceError(StopCode.AST_NODES_BUDGET, '静态投影节点超过预算')
    nodes: list[_Node] = []
    depths: list[int] = []
    for row in raw_nodes:
        if not isinstance(row, list) or len(row) != 5:
            raise _invalid('静态节点条目必须包含五项')
        tag, symbol, sorts, literal, children = row
        if (
            tag not in ('App', 'Assoc', 'LeftAssoc', 'RightAssoc', 'DV', 'String')
            or not isinstance(symbol, str)
            or not isinstance(sorts, list)
            or any(not isinstance(item, str) for item in sorts)
            or (literal is not None and not isinstance(literal, str))
            or not isinstance(children, list)
            or any(type(child) is not int or not 0 <= child < len(nodes) for child in children)
        ):
            raise _invalid('静态节点含非法类型或非后序引用')
        depth = 1 + max((depths[child] for child in children), default=0)
        if depth > budget.max_ast_depth:
            raise TraceError(StopCode.AST_DEPTH_BUDGET, '静态投影深度超过预算')
        nodes.append(_Node(tag, symbol, tuple(sorts), literal, tuple(children)))
        depths.append(depth)
    arena = tuple(nodes)
    if any(
        not isinstance(name, str) or type(index) is not int or not 0 <= index < len(arena)
        for name, index in roots.items()
    ):
        raise _invalid('静态根索引非法')
    return {name: Term(arena, index) for name, index in roots.items()}


def _encode_value(term: Term) -> dict[str, Any]:
    """动态值保存 Bits/Memory/List；未知形状保留拒绝标记及摘要，不猜测为零。"""
    value = unwrap(term)
    if value.symbol == BITS:
        try:
            bits = bit_vector(value)
            return {'kind': 'bits', 'width': bits.width, 'value': bits.value}
        except TraceError:
            pass
    elif value.symbol in (MAP, MAP_EMPTY, MAP_ITEM):
        entries = [[_encode_value(key), _encode_value(item)] for key, item in map_items(value)]
        if all(key['kind'] == item['kind'] == 'bits' for key, item in entries):
            entries.sort(key=lambda pair: (pair[0]['width'], int(pair[0]['value'])))
            return {'kind': 'memory', 'entries': entries}
    elif value.symbol in (LIST, LIST_EMPTY, LIST_ITEM):
        return {'kind': 'list', 'items': [_encode_value(item) for item in list_items(value)]}
    return {
        'kind': 'unsupported',
        'symbol': value.symbol,
        'sorts': list(value.sorts),
        'digest': canonical_digest(term),
    }


def _encode_map(values: dict[str, Term]) -> dict[str, Any]:
    """一次转换完整信号映射，保留内部 ID 和缺失项的区别。"""
    return {name: _encode_value(value) for name, value in values.items()}


def _decode_value(value: Any, budget: Budget, depth: int = 0) -> Term:
    """将有类型值构造为现有消费者需要的小 Term，不恢复完整状态 AST。"""
    if depth > budget.max_ast_depth:
        raise TraceError(StopCode.AST_DEPTH_BUDGET, '有类型值嵌套超过预算')
    if not isinstance(value, dict):
        raise _invalid('动态值必须是有类型对象')
    kind = value.get('kind')
    if kind == 'bits' and set(value) == {'kind', 'width', 'value'}:
        bits = BitVector(width=value['width'], value=value['value'])
        arena = (
            _Node('DV', r'\dv', ('SortInt{}',), bits.value, ()),
            _Node('DV', r'\dv', ('SortInt{}',), str(bits.width), ()),
            _Node('App', BITS, (), None, (0, 1)),
        )
        return Term(arena, 2)
    if kind == 'memory' and set(value) == {'kind', 'entries'} and isinstance(value['entries'], list):
        pairs: list[tuple[Term, Term]] = []
        keys = set()
        for pair in value['entries']:
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or any(not isinstance(item, dict) or item.get('kind') != 'bits' for item in pair)
            ):
                raise _invalid('memory 条目必须是 Bits 地址和值')
            key, item = (_decode_value(part, budget, depth + 1) for part in pair)
            bits = bit_vector(key)
            identity = (bits.width, bits.value)
            if identity in keys:
                raise TraceError(StopCode.INCONSISTENT_EVIDENCE, '投影 memory 含重复地址')
            keys.add(identity)
            pairs.append((key, item))
        return _collection_term(pairs, MAP, MAP_ITEM, MAP_EMPTY)
    if kind == 'list' and set(value) == {'kind', 'items'} and isinstance(value['items'], list):
        items = [(_decode_value(item, budget, depth + 1),) for item in value['items']]
        return _collection_term(items, LIST, LIST_ITEM, LIST_EMPTY)
    if kind == 'unsupported' and set(value) == {'kind', 'symbol', 'sorts', 'digest'}:
        if (
            not isinstance(value['symbol'], str)
            or not isinstance(value['sorts'], list)
            or any(not isinstance(item, str) for item in value['sorts'])
            or not isinstance(value['digest'], str)
            or not _SHA.fullmatch(value['digest'])
        ):
            raise _invalid('不支持值的拒绝标记不完整')
        # 不保留看似可计算的原构造器，确保未知值不会变成合法 Bits 或空 Map。
        return Term((_Node('App', 'ProjectionUnsupportedValue', tuple(value['sorts']), value['digest'], ()),), 0)
    raise _invalid('动态值编码不受支持', kind=kind)


def _collection_term(items: Any, concat: str, item_symbol: str, empty: str) -> Term:
    """将已经很小的值节点合并成扁平集合适配层。"""
    nodes: list[_Node] = []
    item_roots = []
    for item in items:
        children = []
        for value in item:
            packed = _term_pack({'value': value})
            offset = len(nodes)
            nodes.extend(
                _Node(row[0], row[1], tuple(row[2]), row[3], tuple(offset + i for i in row[4]))
                for row in packed['nodes']
            )
            children.append(offset + packed['roots']['value'])
        item_roots.append(len(nodes))
        nodes.append(_Node('App', item_symbol, (), None, tuple(children)))
    nodes.append(_Node('App', concat if item_roots else empty, (), None, tuple(item_roots)))
    return Term(tuple(nodes), len(nodes) - 1)


def _decode_map(value: Any, budget: Budget) -> dict[str, Term]:
    """将 JSON 字典一次转换并缓存；每次查询操作数直接查字典。"""
    if not isinstance(value, dict) or any(not isinstance(name, str) or not name for name in value):
        raise _invalid('动态信号映射必须以非空内部 ID 为键')
    if len(value) > budget.max_ast_nodes:
        raise TraceError(StopCode.AST_NODES_BUDGET, '动态信号数量超过预算')
    return {name: _decode_value(item, budget) for name, item in value.items()}


def _cell_texts(text: str) -> dict[str, str]:
    """扫描括号和字符串定位 cell；不把字符串里的标签或括号当配置结构。"""
    wanted = set(_STATIC + _DYNAMIC)
    stack: list[tuple[str | None, int]] = []
    result: dict[str, str] = {}
    for token in _TOKENS.finditer(text):
        value = token.group()
        if value.startswith('Lbl'):
            name = value[9:-9]
            stack.append((name, token.end()))
        elif value == '(':
            stack.append((None, token.end()))
        elif value == ')':
            if not stack:
                raise _invalid('Kore cell 提取时括号不配对')
            cell_name, start = stack.pop()
            if cell_name in wanted:
                assert cell_name is not None
                if cell_name in result:
                    raise TraceError(StopCode.INCONSISTENT_EVIDENCE, 'Kore 含重复必需 cell', cell=cell_name)
                result[cell_name] = text[start : token.start()]
    if stack or set(result) != wanted:
        raise _invalid('Kore cell 提取不完整', missing=sorted(wanted - set(result)))
    return result


def _parse_cell(text: str, budget: Budget) -> Term:
    """仅在采集时解析指定动态 cell 的内容，查询加载路径不会调用此函数。"""
    from pyk.kore.parser import KoreParser
    from pyk.kore.syntax import DV, App, Assoc, String

    parser = KoreParser(text)
    try:
        root = parser.pattern()
    except (ValueError, RecursionError) as error:
        raise _invalid('动态 cell 无法解析', error=str(error)) from error
    if not parser.eof:
        raise _invalid('动态 cell 含多余内容')
    nodes: list[_Node] = []
    indices: dict[int, int] = {}
    pending: list[tuple[Pattern, bool, int]] = [(root, False, 1)]
    while pending:
        node, visited, depth = pending.pop()
        if id(node) in indices:
            continue
        if len(nodes) > budget.max_ast_nodes or depth > budget.max_ast_depth:
            raise TraceError(StopCode.AST_NODES_BUDGET, '动态 cell 超过结构预算')
        if not visited:
            pending.append((node, True, depth))
            pending.extend((child, False, depth + 1) for child in reversed(node.patterns))
            continue
        if isinstance(node, DV):
            entry = _Node('DV', r'\dv', (node.sort.text,), node.value.value, ())
        elif isinstance(node, (App, Assoc)):
            entry = _Node(
                type(node).__name__,
                node.symbol,
                tuple(sort.text for sort in node.sorts),
                None,
                tuple(indices[id(child)] for child in node.patterns),
            )
        elif isinstance(node, String):
            entry = _Node('String', '', (), node.value, ())
        else:
            raise TraceError(StopCode.UNSUPPORTED_SHAPE, '动态 cell 含未知 pattern')
        indices[id(node)] = len(nodes)
        nodes.append(entry)
    return Term(tuple(nodes), indices[id(root)])


@dataclass(frozen=True)
class ProjectedState(DecodedState):
    """兼容旧查询算法的视图；signals/history 字典仅构造一次。"""

    _signals: dict[str, Term] = field(default_factory=dict)
    _history: dict[str, Term] | None = None
    _history_id: str | None = None
    _load_state: Callable[[str], DecodedState] | None = None
    _register_proc: dict[str, Term] = field(default_factory=dict)

    @property
    def signals(self) -> dict[str, Term]:
        """返回已解码的直接信号映射。"""
        return self._signals

    @property
    def history(self) -> dict[str, Term]:
        """按真实前驱延迟加载 history，不递归加载前驱的 history。"""
        if self._history is None:
            if self._history_id is None or self._load_state is None:
                raise TraceError(StopCode.HISTORY_GAP, '投影缺少可读取的实际前驱')
            previous = self._load_state(self._history_id)
            if previous.fingerprints['signals'] != self.fingerprints['history']:
                raise TraceError(StopCode.INCONSISTENT_EVIDENCE, '投影 history 引用与前驱 signals 不符')
            object.__setattr__(self, '_history', previous.signals)
        assert self._history is not None
        return self._history

    @property
    def register_proc(self) -> dict[str, Term]:
        """返回动态延迟读队列，不能把它当作静态 register 元数据。"""
        return self._register_proc


@dataclass(frozen=True)
class ProjectionCapture:
    """采集结果的工件引用相对运行根；decoded 可供最终 eval 的端口采样复用。"""

    static: ArtifactRef
    state: ArtifactRef
    decoded: DecodedState


class ProjectionWriter:
    """setup 保存静态结构一次；每个 eval 保存当前值和真实历史引用。"""

    def __init__(self, directory: Path, run_id: str, *, budget: Budget | None = None) -> None:
        """绑定新运行根，不覆盖已存在的投影材料。"""
        if not run_id.strip():
            raise _invalid('投影需要非空 run_id')
        self.directory, self.run_id = Path(directory), run_id
        self.budget = budget or Budget()
        self.static: ArtifactRef | None = None
        self._static_cells: dict[str, Term] = {}
        self._static_fingerprints: dict[str, str] = {}
        self._static_text: dict[str, str] = {}
        self._seen: dict[str, str] = {}

    def _write(self, relative: str, document: dict[str, Any], role: str) -> ArtifactRef:
        """以独占创建避免覆盖已登记状态，写入后返回独立 JSON 工件身份。"""
        data = _bytes(document)
        path = self.directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as stream:
            stream.write(data)
        return ArtifactRef(role, relative, hashlib.sha256(data).hexdigest(), len(data))

    def capture(
        self,
        path: Path,
        *,
        state_id: str,
        predecessor: str | None,
        phase: str,
        compression: str = 'none',
        source_sha256: str | None = None,
        decoded: DecodedState | None = None,
        allow_history_gap: bool = False,
    ) -> ProjectionCapture:
        """采集完整 setup 或单次 eval；旧运行可传入已经完整校验的 decoded。"""
        if not state_id or state_id in self._seen:
            raise TraceError(StopCode.DUPLICATE_IDENTITY, '投影 state_id 为空或重复', state_id=state_id)
        if phase not in ('setup', 'post_eval') or (phase == 'setup' and predecessor is not None):
            raise _invalid('投影状态阶段或前驱非法')
        if compression not in ('none', 'gzip'):
            raise _invalid('投影采集不支持此压缩格式')
        opener = gzip.open if compression == 'gzip' else open
        with opener(path, 'rb') as stream:
            raw = stream.read(self.budget.max_state_bytes + 1)
        if len(raw) > self.budget.max_state_bytes:
            raise TraceError(StopCode.STATE_BYTES_BUDGET, '采集源状态超过单文件预算')
        digest = hashlib.sha256(raw).hexdigest()
        if source_sha256 is not None and source_sha256 != digest:
            raise TraceError(StopCode.HASH_MISMATCH, '采集源状态摘要不符')
        fragments = _cell_texts(raw.decode('utf-8'))
        if self.static is None:
            if phase != 'setup':
                raise _invalid('必须先采集 setup 静态结构')
            if decoded is None:
                with KoreReader(self.budget) as reader:
                    decoded = reader.read(path, compression=compression, uncompressed_sha256=digest)
            if decoded.completion.status != 'completed':
                raise TraceError(StopCode.INCOMPLETE_EXECUTION, '不能从未完成 setup 导出静态结构')
            self._static_cells = {name: decoded.cells[name] for name in _STATIC}
            self._static_fingerprints = {name: decoded.fingerprints[name] for name in _STATIC}
            self._static_text = {name: fragments[name] for name in _STATIC}
            self.static = self._write(
                'trace-data/static.json',
                {
                    'format': _FORMAT,
                    'kind': 'static',
                    'run_id': self.run_id,
                    'source_sha256': digest,
                    'cells': _term_pack(self._static_cells),
                },
                'projection_static',
            )
        elif decoded is not None:
            differences = [name for name in _STATIC if decoded.fingerprints[name] != self._static_fingerprints[name]]
            if differences:
                raise TraceError(StopCode.METADATA_CORRUPTION, '旧状态静态结构与 setup 不同', cells=differences)
        elif any(fragments[name] != self._static_text[name] for name in _STATIC):
            raise TraceError(StopCode.METADATA_CORRUPTION, '采集时静态 cell 内容发生变化')
        if decoded is None:
            cells = {name: _parse_cell(fragments[name], self.budget) for name in _DYNAMIC}
            pending = [name for name in ('prog', 'setup', 'cmd') if cells[name].symbol != 'dotk' or cells[name].args]
            if cells['currents'].symbol != "Lbl'Stop'CurrentInfoCellMap" or cells['currents'].args:
                pending.append('currents')
            completion = CompletionEvidence(
                status='incomplete' if pending else 'completed', details={'pending_cells': pending}
            )
            signals, history = string_map(cells['signals']), string_map(cells['history'])
            register_proc = string_map(cells['register-proc'])
        else:
            if decoded.uncompressed_sha256 != digest:
                raise TraceError(StopCode.HASH_MISMATCH, '预解码状态与采集源不符')
            cells, completion = decoded.cells, decoded.completion
            signals, history, register_proc = decoded.signals, decoded.history, decoded.register_proc
        encoded_signals, encoded_history = _encode_map(signals), _encode_map(history)
        signals_digest, history_digest = _digest(encoded_signals), _digest(encoded_history)
        reference = predecessor is not None and predecessor in self._seen
        if reference and predecessor is not None and self._seen[predecessor] != history_digest:
            raise TraceError(StopCode.INCONSISTENT_EVIDENCE, '采集 history 与实际前驱 signals 不一致')
        if phase != 'setup' and not reference and not allow_history_gap:
            raise TraceError(StopCode.HISTORY_GAP, '采集缺少已完成的实际前驱', predecessor=predecessor)
        history_record: dict[str, Any] = {'state_id': predecessor, 'signals_sha256': history_digest}
        if not reference:
            history_record['inline'] = encoded_history
        assert self.static is not None
        document = {
            'format': _FORMAT,
            'kind': 'state',
            'run_id': self.run_id,
            'state_id': state_id,
            'phase': phase,
            'predecessor': predecessor,
            'source_sha256': digest,
            'source_size_bytes': len(raw),
            'static_sha256': self.static.sha256,
            'completion': completion.to_dict(),
            'signals': encoded_signals,
            'signals_sha256': signals_digest,
            'history': history_record,
            'register_proc': _encode_map(register_proc),
            'auxiliary': _term_pack({name: cells[name] for name in ('sv-logs', 'clock')}),
        }
        state = self._write(
            'trace-data/state-' + hashlib.sha256(state_id.encode()).hexdigest() + '.json', document, 'projection_state'
        )
        self._seen[state_id] = signals_digest
        projected = _state_view(
            document, self._static_cells, self._static_fingerprints, self.budget, state.sha256, state.size_bytes, None
        )
        object.__setattr__(projected, '_history', _decode_map(encoded_history, self.budget))
        return ProjectionCapture(self.static, state, projected)


def _state_view(
    document: dict[str, Any],
    static_cells: dict[str, Term],
    fingerprints: dict[str, str],
    budget: Budget,
    artifact_sha256: str,
    size: int,
    load_state: Callable[[str], DecodedState] | None,
) -> ProjectedState:
    """从已绑定身份的 JSON 建立兼容视图；动态字典只解码一次。"""
    signals = _decode_map(document.get('signals'), budget)
    if document.get('signals_sha256') != _digest(document['signals']):
        raise TraceError(StopCode.HASH_MISMATCH, '投影 signals 内容摘要不符')
    history = document.get('history')
    if not isinstance(history, dict) or not isinstance(history.get('signals_sha256'), str):
        raise _invalid('投影 history 缺少引用或摘要')
    if history.get('state_id') != document.get('predecessor'):
        raise TraceError(StopCode.IDENTITY_MISMATCH, 'history 与状态声明的前驱不同')
    history_map = None
    if 'inline' in history:
        history_map = _decode_map(history['inline'], budget)
        if _digest(history['inline']) != history['signals_sha256']:
            raise TraceError(StopCode.HASH_MISMATCH, '内联 history 摘要不符')
    elif not isinstance(history.get('state_id'), str) or not history['state_id']:
        raise _invalid('history 必须有实际前驱或内联初始视图')
    source = document.get('source_sha256')
    if not isinstance(source, str) or not _SHA.fullmatch(source):
        raise _invalid('投影缺少源状态 SHA-256')
    cells = dict(static_cells)
    cells.update(_term_unpack(document.get('auxiliary'), budget))
    if set(cells) != set(_STATIC) | {'sv-logs', 'clock'}:
        raise _invalid('投影 auxiliary cell 集不正确')
    completion = document.get('completion')
    if not isinstance(completion, dict):
        raise _invalid('投影缺少完成状态证据')
    return ProjectedState(
        cells=cells,
        fingerprints={**fingerprints, 'signals': document['signals_sha256'], 'history': history['signals_sha256']},
        completion=CompletionEvidence.from_dict(completion),
        artifact_sha256=artifact_sha256,
        uncompressed_sha256=source,
        read_bytes=size,
        ast_nodes=0,
        ast_depth=0,
        view_bytes=max(size * 8, 1),
        _signals=signals,
        _history=history_map,
        _history_id=history.get('state_id'),
        _load_state=load_state,
        _register_proc=_decode_map(document.get('register_proc'), budget),
    )


class ProjectionReader:
    """读取并缓存一次静态结构；逐状态仅加载 JSON 和小值适配节点。"""

    def __init__(
        self,
        static_path: Path,
        *,
        run_id: str,
        static_sha256: str,
        load_state: Callable[[str], DecodedState] | None = None,
        budget: Budget | None = None,
        verify_artifacts: bool = False,
        deadline: float | None = None,
    ) -> None:
        """外层 RunArtifacts 已验证工件时不重复哈希；独立使用可启用验证。"""
        self.run_id, self.static_sha256, self.load_state = run_id, static_sha256, load_state
        self.budget, self.verify_artifacts = budget or Budget(), verify_artifacts
        self.started_at = time.monotonic()
        self.deadline = min(
            deadline if deadline is not None else float('inf'), self.started_at + self.budget.max_seconds
        )
        self.read_bytes = self.states_read = 0
        self.load_seconds = self.decode_seconds = 0.0
        try:
            document, static_size = self._read(Path(static_path), static_sha256)
            if document.get('kind') != 'static' or document.get('run_id') != run_id:
                raise TraceError(StopCode.IDENTITY_MISMATCH, '静态投影运行身份不符')
            decode_start = time.monotonic()
            try:
                self.cells = _term_unpack(document.get('cells'), self.budget)
                if set(self.cells) != set(_STATIC):
                    raise _invalid('静态投影 cell 集不完整')
                self.fingerprints = {name: canonical_digest(value) for name, value in self.cells.items()}
                self.static_view_bytes = static_size * 8
                if time.monotonic() >= self.deadline:
                    raise TraceError(StopCode.TIME_BUDGET, '静态投影解码已到截止时间')
            finally:
                self.decode_seconds += time.monotonic() - decode_start
        except TraceError as error:
            error.details['read_bytes'] = self.read_bytes
            raise

    @property
    def elapsed_seconds(self) -> float:
        """累计读取时间供调用方计费。"""
        return time.monotonic() - self.started_at

    def _read(self, path: Path, digest: str) -> tuple[dict[str, Any], int]:
        """在实际字节和时间预算内读取 JSON。"""
        if time.monotonic() >= self.deadline:
            raise TraceError(StopCode.TIME_BUDGET, '投影读取已到截止时间')
        remaining = self.budget.max_read_bytes - self.read_bytes
        if remaining <= 0:
            raise TraceError(StopCode.READ_BYTES_BUDGET, '投影累计读取超过预算')
        load_start = time.monotonic()
        try:
            with path.open('rb') as stream:
                raw = stream.read(min(self.budget.max_state_bytes, remaining) + 1)
        except OSError as error:
            raise TraceError(StopCode.MISSING_ARTIFACT, '投影文件不可读取', path=str(path)) from error
        self.read_bytes += len(raw)
        if len(raw) > self.budget.max_state_bytes:
            raise TraceError(StopCode.STATE_BYTES_BUDGET, '投影单文件超过预算')
        if len(raw) > remaining:
            raise TraceError(StopCode.READ_BYTES_BUDGET, '投影累计读取超过预算')
        if self.verify_artifacts and hashlib.sha256(raw).hexdigest() != digest:
            raise TraceError(StopCode.HASH_MISMATCH, '投影 JSON 工件摘要不符')
        self.load_seconds += time.monotonic() - load_start
        decode_start = time.monotonic()
        document = _json(raw)
        self.decode_seconds += time.monotonic() - decode_start
        if time.monotonic() >= self.deadline:
            raise TraceError(StopCode.TIME_BUDGET, '投影解码已到截止时间')
        return document, len(raw)

    def read(
        self,
        path: Path,
        *,
        artifact_sha256: str,
        source_sha256: str | None,
        state_id: str,
        predecessor: str | None,
    ) -> DecodedState:
        """加载一个保持原始 stateID/sourceSHA 的投影，不接触 KoreParser。"""
        if self.states_read >= self.budget.max_states:
            raise TraceError(StopCode.STATE_BUDGET, '投影状态读取次数超过预算')
        self.states_read += 1
        document, size = self._read(Path(path), artifact_sha256)
        expected = {
            'kind': 'state',
            'run_id': self.run_id,
            'state_id': state_id,
            'predecessor': predecessor,
            'static_sha256': self.static_sha256,
        }
        if any(document.get(name) != value for name, value in expected.items()):
            raise TraceError(StopCode.IDENTITY_MISMATCH, '状态投影与运行/状态/前驱身份不一致')
        if source_sha256 is not None and document.get('source_sha256') != source_sha256:
            raise TraceError(StopCode.HASH_MISMATCH, '投影源身份与索引不符')
        decode_start = time.monotonic()
        try:
            decoded = _state_view(
                document, self.cells, self.fingerprints, self.budget, artifact_sha256, size, self.load_state
            )
            if time.monotonic() >= self.deadline:
                raise TraceError(StopCode.TIME_BUDGET, '动态投影解码已到截止时间')
            return decoded
        finally:
            self.decode_seconds += time.monotonic() - decode_start

    def close(self) -> None:
        """投影读取没有子进程；保留与 reader 生命周期一致的接口。"""


def export_projection(
    source: Path,
    output: Path,
    *,
    verify_artifacts: bool = False,
    budget: Budget | None = None,
    relocations: dict[str, Path] | None = None,
) -> Path:
    """只读旧运行并在新目录转换一次；保留原 runID/stateID、缺口和非状态工件引用。"""
    from .artifacts import RunArtifacts

    output = Path(output).expanduser().resolve()
    if output.exists():
        raise _invalid('投影转换输出目录必须新建', path=str(output))
    with RunArtifacts.open(source, budget=budget, relocations=relocations, verify_artifacts=verify_artifacts) as run:
        output.mkdir(parents=True)
        writer = ProjectionWriter(output, run.manifest.run_id, budget=budget)
        artifacts = {}
        for key, ref in run.manifest.artifacts.items():
            # 旧状态可选保留为来源；索引将指向新投影。非状态工件不复制，仅重定位引用。
            path = run.path.parent / ref.path
            if relocations:
                from .artifacts import _relocated

                path = _relocated(path, ref.path, run.relocations)
            if verify_artifacts and ref.role != 'state':
                path = run.resolve(ref)
            artifacts[key] = replace(ref, path=Path(os.path.relpath(path, output)).as_posix())
        converted: dict[str, StateIndexEntry] = {}
        gaps: dict[str, str] = {}
        visiting: set[str] = set()

        def convert(state_id: str) -> None:
            """按实际前驱拓扑导出，不从相邻时间推断连续性。"""
            if state_id in converted:
                return
            if state_id in visiting:
                raise TraceError(StopCode.HISTORY_GAP, '旧运行前驱形成环', state_id=state_id)
            visiting.add(state_id)
            entry = run.states[state_id]
            if entry.predecessor in run.states:
                convert(entry.predecessor)
            if entry.retention != 'retained' or entry.artifact is None:
                converted[state_id] = entry
                visiting.remove(state_id)
                return
            try:
                decoded = run.read_state(state_id)
            except TraceError as error:
                if entry.phase == 'setup' or error.code not in {
                    StopCode.MISSING_ARTIFACT,
                    StopCode.NOT_RETAINED,
                    StopCode.INCOMPLETE_EXECUTION,
                }:
                    raise
                completion = entry.completion
                if error.code == StopCode.INCOMPLETE_EXECUTION:
                    completion = CompletionEvidence(status='incomplete', details={'projection_export': error.message})
                converted[state_id] = replace(entry, artifact=None, retention='missing', completion=completion)
                gaps[state_id] = str(error.code)
                visiting.remove(state_id)
                return
            ref = run.manifest.artifacts[entry.artifact]
            capture = writer.capture(
                run.resolve(ref),
                state_id=state_id,
                predecessor=entry.predecessor,
                phase=entry.phase,
                compression=ref.compression,
                source_sha256=decoded.uncompressed_sha256,
                decoded=decoded,
                allow_history_gap=True,
            )
            key = 'projection:' + state_id
            if key in artifacts:
                raise TraceError(StopCode.DUPLICATE_IDENTITY, '投影工件键与旧运行冲突', key=key)
            artifacts[key] = capture.state
            artifacts['trace_projection_static'] = capture.static
            converted[state_id] = replace(
                entry,
                artifact=key,
                content_sha256=decoded.uncompressed_sha256,
                completion=decoded.completion,
                retention='retained',
            )
            visiting.remove(state_id)

        convert(run.setup_id)
        for state_id in run.states:
            convert(state_id)
        records = [converted[state_id].to_dict() for state_id in run.states]
        records.extend(dump.to_dict() for dump in run.dumps.values())
        index_data = b''.join(_bytes(record) + b'\n' for record in records)
        (output / 'trace-states.jsonl').write_bytes(index_data)
        index = ArtifactRef(
            'state_index', 'trace-states.jsonl', hashlib.sha256(index_data).hexdigest(), len(index_data)
        )
        manifest = replace(
            run.manifest,
            artifacts=artifacts,
            state_index=index,
            protocol={**run.manifest.protocol, 'state_representation': _FORMAT},
            state_coverage={**run.manifest.state_coverage, 'projection_export_gaps': gaps},
            origin=(
                replace(
                    run.manifest.origin,
                    path=Path(os.path.relpath(run.path.parent / run.manifest.origin.path, output)).as_posix(),
                )
                if run.manifest.origin
                else None
            ),
        )
        target = output / 'trace-run.json'
        target.write_text(manifest.to_json(), encoding='utf-8')
        return target
