const { uuid, kind, path } = __CLI__.args;
if (!(await eda.dmt_Project.waitForReady(path, 8000))) throw new Error('Project not ready');
const acceptedType = { schematic: 1, pcb: 3 }[kind];
if (!acceptedType) throw new Error(`Unknown document kind: ${kind}`);
const tab = await eda.dmt_EditorControl.openDocument(uuid);
if (!tab || !(await eda.dmt_EditorControl.waitForDocumentReady(tab, 25000))) {
    throw new Error(`Document not ready: ${uuid}`);
}
const document = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (document?.uuid !== uuid || document.documentType !== acceptedType) {
    throw new Error(`Unexpected active document: ${JSON.stringify(document)}`);
}

const toAsciiEnvelope = payload => ({
    __boardguard_ascii_json__: JSON.stringify(payload).replace(
        /[^\x00-\x7f]/g,
        ch => `\\u${ch.charCodeAt(0).toString(16).padStart(4, '0')}`,
    ),
});

if (kind === 'schematic') {
    const ready = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 25000 });
    if (!ready?.ok) throw new Error(`Schematic state not settled: ${JSON.stringify(ready)}`);
    const result = await eda.sch_ManufactureData.getNetlistFile('boardguard-phase0', 'JLCEDA');
    if (!result?.size) throw new Error('Schematic netlist is empty');
    const netlist = JSON.parse(await result.text());
    const drc = await eda.sch_Drc.check(true, false, true);
    if (!Array.isArray(drc)) throw new Error('Schematic DRC did not return details');
    return toAsciiEnvelope({ document, netlist, drc });
}

const netlist = JSON.parse(await eda.pcb_Net.getNetlist('JLCEDA'));
const components = (await eda.pcb_PrimitiveComponent.getAll()).map(component => ({
    id: component.getState_PrimitiveId(),
    ref: component.getState_Designator(),
    x: component.getState_X(),
    y: component.getState_Y(),
    angle: component.getState_Rotation(),
    layer: component.getState_Layer(),
}));
const lines = (await eda.pcb_PrimitiveLine.getAll()).map(line => ({
    id: line.getState_PrimitiveId(),
    net: line.getState_Net(),
    layer: line.getState_Layer(),
    startX: line.getState_StartX(),
    startY: line.getState_StartY(),
    endX: line.getState_EndX(),
    endY: line.getState_EndY(),
    width: line.getState_LineWidth(),
}));
const drc = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
if (!drc || !Array.isArray(drc.violations)) throw new Error('PCB DRC did not return details');
return toAsciiEnvelope({ document, netlist, components, lines, drc });
