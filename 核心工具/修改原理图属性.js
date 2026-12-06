const { path, uuid, id, newValue } = __CLI__.args;
if (!(await eda.dmt_Project.waitForReady(path, 18000))) throw new Error('Project not ready');
const tab = await eda.dmt_EditorControl.openDocument(uuid);
if (!tab || !(await eda.dmt_EditorControl.waitForDocumentReady(tab, 25000))) {
    throw new Error(`Schematic did not open: ${uuid}`);
}
const info = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (info?.uuid !== uuid || info.documentType !== 1) {
    throw new Error(`Unexpected active schematic: ${JSON.stringify(info)}`);
}
const ready = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 25000 });
if (!ready?.ok) throw new Error(`Schematic not consistent: ${JSON.stringify(ready)}`);
const savedAttribute = await eda.sch_PrimitiveAttribute.modify(id, { value: newValue });
if (!savedAttribute) return { ok: false, stage: 'modify' };
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 25000 });
if (!consistent?.ok) return { ok: false, stage: 'sync', consistent };
const saved = await eda.sch_Document.save();
return { ok: saved === true, saved };
