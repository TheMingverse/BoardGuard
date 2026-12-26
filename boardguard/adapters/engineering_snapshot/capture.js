// 固定的只读操作和两次导航。所有身份来自宿主核过的工程索引和新会话。
const { path, step, before, after } = __CLI__.args;
const editor = eda.dmt_EditorControl;
const select = (v, fields) => v ? Object.fromEntries(fields.map(k => [k, v[k] ?? null])) : null;
const child = v => select(v, ['uuid', 'name', 'itemType', 'parentProjectUuid', 'parentBoardName']);
const page = v => select(v, ['uuid', 'name', 'itemType', 'parentSchematicUuid']);
const same = (x, y) => x === y || (x && y && typeof x === 'object' && typeof y === 'object' &&
    Array.isArray(x) === Array.isArray(y) && Object.keys(x).length === Object.keys(y).length &&
    Object.keys(y).every(k => Object.prototype.hasOwnProperty.call(x, k) && same(x[k], y[k])));

async function context() {
    if (await eda.dmt_Project.waitForReady(path, 15000) !== true) throw Error('PROJECT_NOT_READY');
    const project = await eda.dmt_Project.getCurrentProjectInfo();
    const id = project?.uuid;
    if (!id || (before && id !== before.project.uuid)) throw Error('PROJECT_ID');
    const boards = project.data.filter(v => v.itemType === 'Board');
    const board = boards[0];
    const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
    const q = await eda.sch_SourceDocument.getPersistState({ projectId: id });
    const state = await eda.dmt_Project.getReadyState(id);
    const result = {
        project: select(project, ['uuid', 'friendlyName', 'itemType']), state,
        boardCount: boards.length, other: project.data.filter(v => !['Board', 'Panel'].includes(v.itemType)).length,
        board: select(board, ['name', 'parentProjectUuid']),
        schematic: child(board?.schematic), pcb: child(board?.pcb), pages: board?.schematic?.page?.map(page),
        queue: {ok: q?.ok, folder: q?.value?.isFolder, docs: q?.value?.pendingDocs,
            manifest: q?.value?.pendingManifest, error: !!q?.error ||
                (q?.value?.lastError !== undefined && q.value.lastError !== '')},
        doc: select(doc, ['uuid', 'documentType', 'parentProjectUuid', 'tabId']),
    };
    if (doc && doc.parentProjectUuid === id) {
        result.ready = await editor.getDocumentReadyState(doc.uuid);
        if (doc.uuid === board?.pcb?.uuid) result.current = child(await eda.dmt_Pcb.getCurrentPcbInfo());
        if (doc.uuid === result.pages?.[0]?.uuid)
            result.current = page(await eda.dmt_Schematic.getCurrentSchematicPageInfo());
    }
    return result;
}

async function components(pcb) {
    const api = pcb ? eda.pcb_PrimitiveComponent : eda.sch_PrimitiveComponent;
    const result = [];
    for (const c of await api.getAll()) {
        const id = c.getState_PrimitiveId();
        const row = {id, type: c.getState_PrimitiveType(), uid: c.getState_UniqueId() ?? null,
            ref: c.getState_Designator() ?? null, device: c.getState_Component() ?? null,
            fp: c.getState_Footprint() ?? null};
        if (pcb) {
            row.padState = c.getState_Pads() ?? null;
            const pads = await api.getAllPinsByPrimitiveId(id);
            row.pads = pads?.map(p => ({id: p.getState_PrimitiveId(),
                parent: p.getState_ParentComponentPrimitiveId(), number: p.getState_PadNumber(),
                net: p.getState_Net() ?? null})) ?? null;
        } else {
            row.convert = c.getState_AddIntoPcb() ?? null;
            const pins = row.uid ? await api.getAllPinsByPrimitiveId(id) : undefined;
            row.pins = pins?.map(p => ({id: p.getState_PrimitiveId(),
                number: p.getState_PinNumber(), name: p.getState_PinName()})) ?? null;
        }
        result.push(row);
    }
    return result;
}

// CLI 分块传输长文本时可能截断多字节字符，沿用 BoardGuard 的 ASCII 信封。
const envelope = value => ({
    __boardguard_ascii_json__: JSON.stringify(value).replace(
        /[^\x00-\x7f]/g, ch => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0')),
});
const pre = await context();
let data = null;
if (step !== 'initial' && !same(pre, before)) return envelope({pre, blocked: true});
switch (step) {
    case 'initial':
    case 'final':
        break;
    case 'openPage':
    case 'openPcb': {
        const target = step === 'openPage' ? pre.pages[0] : pre.pcb;
        const tab = await editor.openDocument(target.uuid);
        if (!tab || tab !== after.doc.tabId || await editor.waitForDocumentReady(tab, 25000) !== true)
            throw Error('DOCUMENT_NOT_READY');
        data = tab;
        break;
    }
    case 'schematic': {
        const ready = await eda.sch_Document.waitForAllDocsConsistent({timeoutMs: 25000});
        if (ready?.ok !== true || ready.timeout !== false) throw Error('INCONSISTENT_SCHEMATIC');
        if (!same(await context(), before)) throw Error('PAGE_CHANGED');
        // 原样返回文本，在 Python 端拒绝重复的 JSON 键。
        data = {netlist: await eda.sch_Netlist.getNetlist(), rows: await components(false),
            repeat: await eda.sch_Netlist.getNetlist()};
        break;
    }
    case 'pcb':
        data = await components(true);
        break;
    default:
        throw Error('UNKNOWN_STEP');
}
const post = await context();
return envelope({pre, data, post, valid: same(post, after ?? pre) === true});
