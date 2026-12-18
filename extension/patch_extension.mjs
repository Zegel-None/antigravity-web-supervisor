import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';

function parseArg(flag) {
  const idx = process.argv.indexOf(flag);
  if (idx !== -1 && idx + 1 < process.argv.length) return process.argv[idx + 1];
  const prefix = `${flag}=`;
  const eq = process.argv.find((a) => a.startsWith(prefix));
  return eq ? eq.slice(prefix.length) : '';
}

const extDirArg = parseArg('--ext-dir') || process.env.MCP_EXT_DIR || '';
if (!extDirArg) {
  console.error('Usage: node extension/patch_extension.mjs --ext-dir <path-to-MCP-SuperAssistant-G-unpacked-dir> [--backup-dir <dir>]');
  console.error('   or: MCP_EXT_DIR=<path> node extension/patch_extension.mjs');
  process.exit(1);
}
const EXT_DIR = path.resolve(extDirArg);
const BACKUP_DIR = path.resolve(parseArg('--backup-dir') || process.env.MCP_EXT_BACKUP_DIR || path.join(EXT_DIR, '.supervisor-backups'));
const BRIDGE_URL = (parseArg('--bridge-url') || process.env.WEB_SUPERVISOR_BRIDGE_URL || 'http://127.0.0.1:17755').replace(/\/+$/, '');
fs.mkdirSync(BACKUP_DIR, { recursive: true });

const EXT_BUNDLE = path.join(EXT_DIR, 'content', 'index.iife.js');
const BACKUP_BUNDLE = path.join(BACKUP_DIR, 'index.iife.js.v0.3.0.bak');
const PATCH1_ANCHOR = 'tS=["list_projects","work_on_project","search_project_texts","read_files","run_shell"]';
const BG_ANCHOR = 'B.debug("Background script loaded");';

function isPristineContentBundle(src) {
  return typeof src === 'string' && src.includes(PATCH1_ANCHOR) && !src.includes('__mcpSupervisorHandleCmd');
}

function isPristineBackgroundBundle(src) {
  return typeof src === 'string' && src.includes(BG_ANCHOR) && !src.includes('__initAtpBridge');
}

function findPristineBackupCandidate(fileName, validator) {
  const candidates = [
    path.join(BACKUP_DIR, fileName),
    path.join(EXT_DIR, 'backups', fileName),
    path.join(path.dirname(EXT_DIR), 'webcodex-media-facade', 'backups', fileName),
    path.join(path.dirname(EXT_DIR), 'backups', fileName),
  ];
  for (const cand of candidates) {
    if (!fs.existsSync(cand)) continue;
    try {
      const text = fs.readFileSync(cand, 'utf8').replace(/^\uFEFF/, '');
      if (validator(text)) return { path: cand, text };
    } catch {}
  }
  return null;
}

if (!fs.existsSync(EXT_BUNDLE)) {
  console.error(`Extension bundle not found: ${EXT_BUNDLE}`);
  process.exit(1);
}

// Resolve a VERIFIED pristine v0.3.0 content bundle; NEVER overwrite backup with an already-patched bundle!
let code = '';
const liveContentText = fs.readFileSync(EXT_BUNDLE, 'utf8').replace(/^\uFEFF/, '');
const existingPristine = findPristineBackupCandidate('index.iife.js.v0.3.0.bak', isPristineContentBundle);
if (existingPristine) {
  code = existingPristine.text;
  if (path.resolve(existingPristine.path) !== path.resolve(BACKUP_BUNDLE)) {
    fs.copyFileSync(existingPristine.path, BACKUP_BUNDLE);
    console.log(`Synced verified pristine backup into ${BACKUP_BUNDLE} (from ${existingPristine.path})`);
  }
} else if (isPristineContentBundle(liveContentText)) {
  fs.copyFileSync(EXT_BUNDLE, BACKUP_BUNDLE);
  code = liveContentText;
  console.log(`Created verified pristine backup: ${BACKUP_BUNDLE}`);
} else {
  throw new Error(
    `[Pristine Check] Neither ${EXT_BUNDLE} nor ${BACKUP_BUNDLE} is an unpatched MCP-SuperAssistant-G v0.3.0 bundle ` +
    `(refusing to back up an already-patched file). Restore original v0.3.0 files or pass --backup-dir <dir-with-pristine-v0.3.0-bak>.`
  );
}

function replaceExact(label, target, replacement) {
  const first = code.indexOf(target);
  if (first === -1) {
    throw new Error(`[${label}] Target anchor not found`);
  }
  const second = code.indexOf(target, first + target.length);
  if (second !== -1) {
    throw new Error(`[${label}] Target anchor is not unique (found at ${first} and ${second})`);
  }
  code = code.slice(0, first) + replacement + code.slice(first + target.length);
  console.log(`Applied ${label} @ ${first}`);
}

// Patch 1: Register full-power WebCodex core tools + render_pdf_pages & read_media in TOOL INDEX (tS)
replaceExact(
  'Patch 1 (TOOL INDEX core tools tS)',
  'tS=["list_projects","work_on_project","search_project_texts","read_files","run_shell"]',
  'tS=["list_projects","work_on_project","search_project_texts","search_file_context","read_files","edit_project_files","run_shell","run_script","list_jobs","observe_jobs","wait_for_job_readiness","review_changes","project_validate","project_build","project_format","render_pdf_pages","read_media"]'
);

// Patch 1b: Add visual/PDF inspection rule to WEBCODEX RULES (O2, hh, eS)
const RULES_TARGET = `O2=["edit_project_files","run_shell","run_script","work_on_project","list_projects","search_project_texts","read_files"],_2=(o,r)=>{if(o===r)return{prefix:"",full:o};for(const e of[".","__"]){const n=\`\${e}\${r}\`;if(o.endsWith(n)&&o.length>n.length)return{prefix:o.slice(0,-n.length),full:o}}return null},hh=o=>{var x;if(!o||o.length===0)return null;const r=new Map;for(const S of o){const E=(x=S==null?void 0:S.name)==null?void 0:x.trim();if(E)for(const A of O2){const k=_2(E,A);if(!k)continue;const N=r.get(k.prefix)??new Map;(!N.has(A)||E<N.get(A))&&N.set(A,k.full),r.set(k.prefix,N)}}const e=S=>!!(S&&(S.has("edit_project_files")||S.has("search_project_texts")||S.has("read_files")||S.has("run_shell")||S.has("run_script"))),n=[...r.entries()].filter(([S,E])=>/^(?:mcp__)?webcodex$/i.test(S)&&e(E)).map(([,S])=>S),a=[...r.entries()].filter(([S,E])=>S===""&&e(E)&&!!E.has("run_shell")&&(E.has("work_on_project")||E.has("list_projects"))).map(([,S])=>S),s=n.length?n:a;if(s.length!==1)return null;const u=s[0],d=u.get("edit_project_files"),f=u.get("run_shell"),h=u.get("run_script"),m=u.get("search_project_texts"),b=u.get("read_files");return!d&&!f&&!h&&!m&&!b?null:{...d?{editProjectFiles:d}:{},...f?{runShell:f}:{},...h?{runScript:h}:{},...m?{searchProjectTexts:m}:{},...b?{readFiles:b}:{}}},eS=o=>{const r=hh(o);if(!r)return"";const e=[],n=[];if(r.searchProjectTexts&&n.push(\`In \\\`\${r.searchProjectTexts}\\\`, start from \\\`{project, queries: [{pattern, path?}]}\\\` (keep \\\`path\\\` inside \\\`queries[]\\\`; use only schema-declared top-level fields; omit \\\`context_before\\\`/\\\`context_after\\\`, <=5 only for unique defs).\`),r.readFiles&&n.push(\`Combine needed file ranges into one \\\`\${r.readFiles}\\\` call (use \\\`start_line\\\`+\\\`limit\\\`, not \\\`end_line\\\`; targeted when scouting; full context for files you edit); never re-read unchanged code.\`),n.length>0&&e.push(\`- \${n.join(" ")}\`),r.editProjectFiles&&e.push(\`- \\\`\${r.editProjectFiles}\\\`: \\\`project\\\` and \\\`changes[]\\\` with \\\`kind\\\`+\\\`path\\\`. Skip multiline, quote-heavy or angle-bracket edits. Never retry on error.\`),r.runShell){const a=r.runScript?\`Large/nested-quote scripts (read/parse/edit): \\\`\${r.runScript}\\\`.\`:"Split long scripts.";e.push(\`- \${a} \\\`\${r.runShell}\\\`: \\\`shell:"bash"\\\`+\\\`<<'EOF'\\\`. Default PowerShell: omit \\\`shell\\\`, pipe a multiline here-string to \\\`python -\\\`. No long/quoted \\\`python -c\\\`. \\\`replace/split/join\\\` or \\\`r'...'\\\`; verify edits in same call.\`)}else r.runScript?e.push(\`- Scripts/edits via \\\`\${r.runScript}\\\`: literal \\\`replace\\\`/\\\`split\\\`/\\\`join\\\` or Python \\\`r'...'\\\` for backslashes; verify edited lines in same call.\`):r.editProjectFiles&&e.push("- No WebCodex \`run_shell\` is available; stop and report instead of inventing tools (within project permissions/scope).");return e.length===0?"":\`WEBCODEX RULES
\${e.join(\`
\`)}\`}`;

const RULES_REPLACEMENT = `O2=["edit_project_files","run_shell","run_script","work_on_project","list_projects","search_project_texts","read_files","render_pdf_pages","read_media"],_2=(o,r)=>{if(o===r)return{prefix:"",full:o};for(const e of[".","__"]){const n=\`\${e}\${r}\`;if(o.endsWith(n)&&o.length>n.length)return{prefix:o.slice(0,-n.length),full:o}}return null},hh=o=>{var x;if(!o||o.length===0)return null;const r=new Map;for(const S of o){const E=(x=S==null?void 0:S.name)==null?void 0:x.trim();if(E)for(const A of O2){const k=_2(E,A);if(!k)continue;const N=r.get(k.prefix)??new Map;(!N.has(A)||E<N.get(A))&&N.set(A,k.full),r.set(k.prefix,N)}}const e=S=>!!(S&&(S.has("edit_project_files")||S.has("search_project_texts")||S.has("read_files")||S.has("run_shell")||S.has("run_script")||S.has("render_pdf_pages")||S.has("read_media"))),n=[...r.entries()].filter(([S,E])=>/^(?:mcp__)?webcodex$/i.test(S)&&e(E)).map(([,S])=>S),a=[...r.entries()].filter(([S,E])=>S===""&&e(E)&&!!E.has("run_shell")&&(E.has("work_on_project")||E.has("list_projects"))).map(([,S])=>S),s=n.length?n:a;if(s.length!==1)return null;const u=s[0],d=u.get("edit_project_files"),f=u.get("run_shell"),h=u.get("run_script"),m=u.get("search_project_texts"),b=u.get("read_files"),rp=u.get("render_pdf_pages"),rm=u.get("read_media");return!d&&!f&&!h&&!m&&!b&&!rp&&!rm?null:{...d?{editProjectFiles:d}:{},...f?{runShell:f}:{},...h?{runScript:h}:{},...m?{searchProjectTexts:m}:{},...b?{readFiles:b}:{},...rp?{renderPdfPages:rp}:{},...rm?{readMedia:rm}:{}}},eS=o=>{const r=hh(o);if(!r)return"";const e=[],n=[];if(r.searchProjectTexts&&n.push(\`In \\\`\${r.searchProjectTexts}\\\`, start from \\\`{project, queries: [{pattern, path?}]}\\\` (keep \\\`path\\\` inside \\\`queries[]\\\`; use only schema-declared top-level fields; omit \\\`context_before\\\`/\\\`context_after\\\`, <=5 only for unique defs).\`),r.readFiles&&n.push(\`Combine needed file ranges into one \\\`\${r.readFiles}\\\` call (use \\\`start_line\\\`+\\\`limit\\\`, not \\\`end_line\\\`; targeted when scouting; full context for files you edit); never re-read unchanged code.\`),n.length>0&&e.push(\`- \${n.join(" ")}\`),r.editProjectFiles&&e.push(\`- \\\`\${r.editProjectFiles}\\\`: \\\`project\\\` and \\\`changes[]\\\` with \\\`kind\\\`+\\\`path\\\`. Skip multiline, quote-heavy or angle-bracket edits. Never retry on error.\`),r.runShell){const a=r.runScript?\`Large/nested-quote scripts (read/parse/edit): \\\`\${r.runScript}\\\`.\`:"Split long scripts.";e.push(\`- \${a} \\\`\${r.runShell}\\\`: \\\`shell:"bash"\\\`+\\\`<<'EOF'\\\`. Default PowerShell: omit \\\`shell\\\`, pipe a multiline here-string to \\\`python -\\\`. No long/quoted \\\`python -c\\\`. \\\`replace/split/join\\\` or \\\`r'...'\\\`; verify edits in same call.\`)}else r.runScript?e.push(\`- Scripts/edits via \\\`\${r.runScript}\\\`: literal \\\`replace\\\`/\\\`split\\\`/\\\`join\\\` or Python \\\`r'...'\\\` for backslashes; verify edited lines in same call.\`):r.editProjectFiles&&e.push("- No WebCodex \`run_shell\` is available; stop and report instead of inventing tools (within project permissions/scope).");if(r.renderPdfPages&&r.readMedia)e.push(\`- Visual/PDF inspection: use \\\`\${r.renderPdfPages}\\\` (1..6 1-based \\\`pages\\\`, optional \\\`dpi\\\` 72..350 default 180, \\\`crop_norm\\\` [x0,y0,x1,y1], \\\`format\\\` "webp"|"png") or \\\`\${r.readMedia}\\\` (\\\`items: [{path, crop_norm?, max_long_edge?}]\\\`). Returned images attach natively as multimodal files alongside <function_result>; never base64-encode images via \\\`run_shell\\\` or stitch pages into low-res grids.\`);else if(r.renderPdfPages)e.push(\`- Visual/PDF inspection: use \\\`\${r.renderPdfPages}\\\` (1..6 1-based \\\`pages\\\`, optional \\\`dpi\\\` 72..350 default 180, \\\`crop_norm\\\` [x0,y0,x1,y1], \\\`format\\\` "webp"|"png"). Returned images attach natively as multimodal files alongside <function_result>; never base64-encode images via \\\`run_shell\\\` or stitch pages into low-res grids.\`);else if(r.readMedia)e.push(\`- Visual inspection: use \\\`\${r.readMedia}\\\` (\\\`items: [{path, crop_norm?, max_long_edge?}]\\\`). Returned images attach natively as multimodal files alongside <function_result>; never base64-encode images via \\\`run_shell\\\`.\`);e.push("- Long jobs: use \`observe_jobs(wait_secs: 75)\` and \`run_shell(sync_wait_secs: 45..50)\` instead of 15-20s short-polling.");return e.length===0?"":\`WEBCODEX RULES
\${e.join(\`
\`)}\`}`;

replaceExact('Patch 1b (WEBCODEX RULES visual/PDF inspection)', RULES_TARGET, RULES_REPLACEMENT);

// Patch 1c: Add compact visual/PDF reminder to compact reminder generator
const SI_TARGET = `u!=null&&u.runScript&&(d=\`
WebCodex scripts: use \${u.runScript} (raw r'...' for backslashes).\`,f=\`
Scripts: \${u.runScript} (r'...' for backslashes).\`);const h=r?Q0(o):null;`;

const SI_REPLACEMENT = `u!=null&&u.runScript&&(d=\`
WebCodex scripts: use \${u.runScript} (raw r'...' for backslashes).\`,f=\`
Scripts: \${u.runScript} (r'...' for backslashes).\`);if(u&&(u.renderPdfPages||u.readMedia)){const _vt=[u.renderPdfPages,u.readMedia].filter(Boolean).join("/");d+=\`
Visual: use \${_vt} for PDF/images (native attachments; never base64 via run_shell).\`,f+=\`
Visual: \${_vt} (native images, no base64).\`}const h=r?Q0(o):null;`;

replaceExact('Patch 1c (compact reminder visual rule)', SI_TARGET, SI_REPLACEMENT);

// Patch 2a: AI Studio native paste / file input / drag-drop media injection + upload-readiness polling helpers
const GP_TARGET = `gP=async o=>{try{if(navigator.userAgent.toLowerCase().includes("firefox")){Ue.debug("Firefox detected: Using file input method");let e=document.querySelector('input[type="file"]');if(!e){Ue.debug("No file input found, attempting to click Add button to create it");const n=document.querySelector('button[aria-label*="Insert assets"], button[iconname="add_circle"]');n&&(n.click(),Ue.debug("Clicked Add button, waiting for file input to appear"),await new Promise(a=>setTimeout(a,300)),e=document.querySelector('input[type="file"]'))}if(e){const n=new DataTransfer;return n.items.add(o),e.files=n.files,e.dispatchEvent(new Event("change",{bubbles:!0})),Ue.debug(\`File attached via input element (Firefox): \${o.name}\`),!0}return Ue.debug("Firefox file input method failed: No file input element found"),!1}else{Ue.debug("Chrome/Other browser detected: Using drag-and-drop method");const e=pr()?xa():yo();if(!e)return Ue.debug("Could not find AiStudio input element for file attachment"),!1;const n=new DataTransfer;n.items.add(o);const a=new DragEvent("dragover",{bubbles:!0,cancelable:!0,dataTransfer:n}),s=new DragEvent("drop",{bubbles:!0,cancelable:!0,dataTransfer:n});e.addEventListener("dragover",u=>u.preventDefault(),{once:!0}),e.dispatchEvent(a),e.dispatchEvent(s);try{await navigator.clipboard.write([new ClipboardItem({[o.type]:o})]),e.focus(),Ue.debug("File copied to clipboard, user can now paste manually if needed")}catch(u){Ue.debug(\`Could not copy to clipboard: \${u}\`)}return Ue.debug(\`Attached file \${o.name} to AiStudio input (Chrome)\`),!0}}catch(r){const e=r instanceof Error?r.message:String(r);return Ue.debug(\`Error attaching file to AiStudio input: \${e}\`),Ue.error("Error attaching file to AiStudio input:",r),!1}}`;

const GP_REPLACEMENT = `__mcpIsVisibleEl=a=>{if(!a||!a.isConnected)return!1;if(a.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, .function-block"))return!1;const r=typeof window<"u"&&window.getComputedStyle?window.getComputedStyle(a):null;return r?r.display!=="none"&&r.visibility!=="hidden"&&r.opacity!=="0":!0},__mcpGetAIStudioComposerRoot=a=>{if(!a)return document;return a.closest("ms-prompt-box")||a.closest(".prompt-box-container")||a.closest("ms-applet-generator-form")||a.closest("footer")||a.parentElement||document},__mcpCountAIStudioMediaCards=a=>{const r=a||document,e='ms-prompt-media, ms-media-item, ms-image-chunk, ms-file-chunk, ms-chunk-preview, ms-attachment, [class*="media-chip"], [class*="attachment-chip"], [class*="file-chip"], [class*="prompt-media"], [class*="image-preview"], [class*="thumbnail-container"], .media-item, .file-preview, img[src^="blob:"], img[src^="data:"], img[src*="googleusercontent.com"]',n=Array.from(r.querySelectorAll(e)).filter(__mcpIsVisibleEl),o=[];for(const l of n)n.some(u=>u!==l&&u.contains(l))||o.push(l);return o.length},__mcpHasAIStudioUploadSpinner=a=>{const r=a||document,e='mat-progress-spinner, mat-spinner, mat-progress-bar, [role="progressbar"], .mdc-circular-progress, .mdc-linear-progress, [aria-busy="true"], [class*="upload-progress"], [class*="uploading"], [class*="spinner"]';return Array.from(r.querySelectorAll(e)).some(__mcpIsVisibleEl)},__mcpBuildDataTransfer=a=>{const r=new DataTransfer;for(const e of a)e&&r.items.add(e);return r},__mcpInjectAIStudioFiles=async a=>{const r=(Array.isArray(a)?a:[a]).filter(Boolean);if(r.length===0)return{ok:!1,beforeCount:0,expectedNew:0,injectedAt:Date.now()};const e=pr()?xa():yo();if(!e)return Ue.debug("Could not find AI Studio input element for media injection"),{ok:!1,beforeCount:0,expectedNew:r.length,injectedAt:Date.now()};const n=__mcpGetAIStudioComposerRoot(e),o=__mcpCountAIStudioMediaCards(n),l=__mcpHasAIStudioUploadSpinner(n),u=()=>__mcpCountAIStudioMediaCards(n)>o||!l&&__mcpHasAIStudioUploadSpinner(n),d=async(m=420)=>{const x=Date.now()+m;for(;Date.now()<x;){if(u())return!0;await new Promise(S=>setTimeout(S,60))}return u()},h=__mcpBuildDataTransfer(r);try{e.focus()}catch{}let f=!1;try{const m=new ClipboardEvent("paste",{bubbles:!0,cancelable:!0,composed:!0,clipboardData:h});try{if(!m.clipboardData||!m.clipboardData.files||m.clipboardData.files.length===0){Object.defineProperty(m,"clipboardData",{value:h,configurable:!0})}}catch{}e.dispatchEvent(m),Ue.debug(\`Dispatched paste event with \${r.length} file(s) to AI Studio composer\`),f=await d(420)}catch(m){Ue.debug(\`AI Studio paste event failed: \${m}\`)}if(!f){const m=n.querySelector('input[type="file"]')||document.querySelector('input[type="file"]');if(m)try{const x=__mcpBuildDataTransfer(r),S=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"files");S&&S.set?S.set.call(m,x.files):m.files=x.files,m.dispatchEvent(new Event("input",{bubbles:!0})),m.dispatchEvent(new Event("change",{bubbles:!0})),Ue.debug(\`Fallback: injected \${r.length} file(s) via <input type="file">\`),f=await d(420)}catch(x){Ue.debug(\`AI Studio file input fallback failed: \${x}\`)}}if(!f)try{const m=__mcpBuildDataTransfer(r),x=n!==document?n:e,S=new DragEvent("dragenter",{bubbles:!0,cancelable:!0,dataTransfer:m}),T=new DragEvent("dragover",{bubbles:!0,cancelable:!0,dataTransfer:m}),A=new DragEvent("drop",{bubbles:!0,cancelable:!0,dataTransfer:m});x.addEventListener("dragover",k=>k.preventDefault(),{once:!0}),x.dispatchEvent(S),x.dispatchEvent(T),x.dispatchEvent(A),Ue.debug(\`Fallback: dispatched drag-drop with \${r.length} file(s)\`),f=!0}catch(m){Ue.debug(\`AI Studio drag-drop fallback failed: \${m}\`)}return{ok:!0,beforeCount:o,expectedNew:r.length,injectedAt:Date.now()}},__mcpWaitAIStudioMediaReady=(a,r,e=2e4,n)=>new Promise(o=>{if(!r){o(!0);return}const l=Date.now(),u=Math.max(0,350-(l-(r.injectedAt||l)));let d=0;const h=()=>{const m=pr()?xa():a||yo();if(!m)return!1;const x=__mcpGetAIStudioComposerRoot(m),S=__mcpCountAIStudioMediaCards(x),T=__mcpHasAIStudioUploadSpinner(x),A=pr()?Th(x):Uf(m),k=!!A&&(pr()?hS(A):Df(A)),R=Date.now()-l,j=S>=r.beforeCount+r.expectedNew||R>=2500&&S>r.beforeCount;return j&&!T&&k},f=setInterval(()=>{if(n&&!n()){clearInterval(f),o(!1);return}const m=Date.now()-l;if(m>=e){clearInterval(f);const x=pr()?xa():a||yo(),S=x?__mcpGetAIStudioComposerRoot(x):document,T=x&&__mcpHasAIStudioUploadSpinner(S),A=x?(pr()?Th(S):Uf(x)):null,k=!!A&&(pr()?hS(A):Df(A));Ue.warn(\`AI Studio media upload readiness timed out after \${e}ms (spinner=\${!!T}, btnReady=\${k})\`),o(!T&&k);return}if(m<u)return;h()?(d++,d>=2&&(clearInterval(f),Ue.debug("AI Studio media attachments uploaded and Run button ready"),o(!0))):d=0},150)}),gP=async o=>{try{return(await __mcpInjectAIStudioFiles(o)).ok}catch(r){const e=r instanceof Error?r.message:String(r);return Ue.debug(\`Error attaching file to AiStudio input: \${e}\`),Ue.error("Error attaching file to AiStudio input:",r),!1}}`;

replaceExact('Patch 2a (AI Studio media injection + readiness helpers)', GP_TARGET, GP_REPLACEMENT);

// Patch 2b: AIStudioAdapter.attachMediaFiles + submitForm wait gate
const SUBMIT_TARGET = `async submitForm(e){var d,f;if(pr()){if(!await cP(5e3,e==null?void 0:e.canProceed))return this.emitExecutionFailed("submitForm","AI Studio Apps composer busy or context changed before flush"),!1;if(!await ve.flushBeforeSubmit(this))return this.emitExecutionFailed("submitForm","Chip flush failed"),!1;if(e!=null&&e.canProceed&&!e.canProceed())return this.emitExecutionFailed("submitForm","Automation context changed before submit"),!1;try{const b=await uP(5e3,e==null?void 0:e.canProceed);return b?this.emitExecutionCompleted("submitForm",{formElement:((d=e==null?void 0:e.formElement)==null?void 0:d.tagName)||"ms-applet-generator-form"},{success:!0,method:"aistudioApps"}):this.emitExecutionFailed("submitForm","Failed to submit /app/apps prompt"),b}catch(b){const x=b instanceof Error?b.message:String(b);return this.emitExecutionFailed("submitForm",x),!1}}if(!await ve.flushBeforeSubmit(this))return this.emitExecutionFailed("submitForm","Chip flush failed"),!1;if(e!=null&&e.canProceed&&!e.canProceed())return this.emitExecutionFailed("submitForm","Automation context changed before submit"),!1;this.context.logger.debug("Attempting to submit AI Studio chat input");let a=!1,s=!1;const u=()=>{AM(),a=!0};try{return await pP(5e3,e==null?void 0:e.canProceed,u,()=>{var m;s=!0,(m=e==null?void 0:e.onBusy)==null||m.call(e)},(e==null?void 0:e.deferWhenBusy)===!0)?(this.emitExecutionCompleted("submitForm",{formElement:((f=e==null?void 0:e.formElement)==null?void 0:f.tagName)||"unknown"},{success:!0,method:"chatInputHandler"}),`;

const SUBMIT_REPLACEMENT = `async attachMediaFiles(e){const n=(Array.isArray(e)?e:[e]).filter(Boolean);if(n.length===0)return!1;try{if(!this.supportsFileUpload())return this.emitExecutionFailed("attachFile","File upload not supported on current page"),!1;const o=await __mcpInjectAIStudioFiles(n);if(!o.ok)return this.emitExecutionFailed("attachFile","Failed to inject media files into AI Studio composer"),!1;if(this._pendingMediaState){this._pendingMediaState={beforeCount:this._pendingMediaState.beforeCount,expectedNew:this._pendingMediaState.expectedNew+o.expectedNew,injectedAt:o.injectedAt}}else this._pendingMediaState=o;for(const l of n)this.emitExecutionCompleted("attachFile",{fileName:l.name,fileType:l.type,fileSize:l.size},{success:!0,method:"pasteOrInput"});return!0}catch(o){const l=o instanceof Error?o.message:String(o);return this.emitExecutionFailed("attachFile",l),!1}}async submitForm(e){var d,f;if(pr()){if(!await cP(15e3,e==null?void 0:e.canProceed))return this.emitExecutionFailed("submitForm","AI Studio Apps composer busy or context changed before flush"),!1;if(!await ve.flushBeforeSubmit(this))return this.emitExecutionFailed("submitForm","Chip flush failed"),!1;if(e!=null&&e.canProceed&&!e.canProceed())return this.emitExecutionFailed("submitForm","Automation context changed before submit"),!1;const _pendingMedia=this._pendingMediaState;if(_pendingMedia){this._pendingMediaState=null;if(!await __mcpWaitAIStudioMediaReady(xa(),_pendingMedia,2e4,e==null?void 0:e.canProceed))return this.emitExecutionFailed("submitForm","AI Studio media upload not ready before submit"),!1}try{try{od();}catch{}const b=await uP(_pendingMedia?2e4:15e3,e==null?void 0:e.canProceed);return b?(window.__mcpWatchdog&&window.__mcpWatchdog.markActivity("submit"),this.emitExecutionCompleted("submitForm",{formElement:((d=e==null?void 0:e.formElement)==null?void 0:d.tagName)||"ms-applet-generator-form"},{success:!0,method:"aistudioApps"})):this.emitExecutionFailed("submitForm","Failed to submit /app/apps prompt"),b}catch(b){const x=b instanceof Error?b.message:String(b);return this.emitExecutionFailed("submitForm",x),!1}}if(!await ve.flushBeforeSubmit(this))return this.emitExecutionFailed("submitForm","Chip flush failed"),!1;if(e!=null&&e.canProceed&&!e.canProceed())return this.emitExecutionFailed("submitForm","Automation context changed before submit"),!1;const _pendingMedia=this._pendingMediaState;if(_pendingMedia){this._pendingMediaState=null;if(!await __mcpWaitAIStudioMediaReady(yo(),_pendingMedia,2e4,e==null?void 0:e.canProceed))return this.emitExecutionFailed("submitForm","AI Studio media upload not ready before submit"),!1}this.context.logger.debug("Attempting to submit AI Studio chat input");let a=!1,s=!1;const u=()=>{AM(),a=!0,window.__mcpWatchdog&&window.__mcpWatchdog.markActivity("submit")};try{return await pP(_pendingMedia?2e4:15e3,e==null?void 0:e.canProceed,u,()=>{var m;s=!0,(m=e==null?void 0:e.onBusy)==null||m.call(e)},(e==null?void 0:e.deferWhenBusy)===!0)?(this.emitExecutionCompleted("submitForm",{formElement:((f=e==null?void 0:e.formElement)==null?void 0:f.tagName)||"unknown"},{success:!0,method:"chatInputHandler"}),`;

replaceExact('Patch 2b (AIStudioAdapter.attachMediaFiles + submitForm gate)', SUBMIT_TARGET, SUBMIT_REPLACEMENT);

// Patch 3a: Strip ImageContent base64 and decode to File[] in li()
const LI_EXTRACT_TARGET = `if(e){let A="";const k=Et("div",{className:"function-result-success"});if(typeof n=="object"&&n!==null)if(n.content&&Array.isArray(n.content)){const ie=n.content.filter(fe=>fe.type==="text"&&fe.text).map(fe=>fe.text);A=ie.length>0?ie.join(\`
\`):JSON.stringify(n,null,2)}else A=JSON.stringify(n,null,2);else A=String(n);`;

const LI_EXTRACT_REPLACEMENT = `if(e){const __mcpExtractToolResult=_res=>{if(typeof _res!="object"||_res===null)return{text:String(_res),mediaFiles:[]};if(_res.content&&Array.isArray(_res.content)){const _txt=_res.content.filter(_c=>_c&&_c.type==="text"&&typeof _c.text=="string").map(_c=>_c.text),_imgs=_res.content.filter(_c=>_c&&_c.type==="image"&&typeof _c.data=="string"&&_c.data.length>0);let _metaList=null;if(_txt.length>0)try{const _p=JSON.parse(_txt[0]);_metaList=Array.isArray(_p==null?void 0:_p.pages)?_p.pages:Array.isArray(_p==null?void 0:_p.items)?_p.items:null}catch{}const _files=[],_lines=[];return _imgs.forEach((_im,_idx)=>{const _mime=(_im.mimeType||"image/webp").trim()||"image/webp",_ext=_mime.includes("png")?"png":_mime.includes("jpeg")||_mime.includes("jpg")?"jpg":_mime.includes("gif")?"gif":"webp",_iMeta=(_im._meta&&typeof _im._meta=="object"?_im._meta:null)||{},_tMeta=(_metaList&&_metaList[_idx])||{},_fname=_im.filename||_iMeta.filename||_tMeta.filename||\`mcp_image_\${_idx+1}.\${_ext}\`;try{const _bin=atob(_im.data.replace(/\\s+/g,"")),_bytes=new Uint8Array(_bin.length);for(let _k=0;_k<_bin.length;_k++)_bytes[_k]=_bin.charCodeAt(_k);const _file=new File([_bytes],_fname,{type:_mime,lastModified:Date.now()});_files.push(_file);const _dims=_iMeta.width&&_iMeta.height?\`\${_iMeta.width}x\${_iMeta.height}\`:Array.isArray(_tMeta.pixel_size)&&_tMeta.pixel_size.length===2?\`\${_tMeta.pixel_size[0]}x\${_tMeta.pixel_size[1]}\`:"",_kb=Math.max(1,Math.round(_bytes.length/1024));_lines.push(\`[Attached media: \${_fname} (\${_mime}\${_dims?\`, \${_dims}\`:""}, \${_kb}KB)]\`);}catch(_err){_lines.push(\`[Failed to decode media: \${_fname} (\${_mime})]\`);ze.warn("Failed to decode MCP ImageContent:",_err)}}),{text:[..._txt,..._lines].join(\`
\`),mediaFiles:_files}}return{text:JSON.stringify(_res,null,2),mediaFiles:[]}};let{text:A,mediaFiles:_mcpMediaFiles}=__mcpExtractToolResult(n);const k=Et("div",{className:"function-result-success"});`;

replaceExact('Patch 3a (li() extract ImageContent & strip base64)', LI_EXTRACT_TARGET, LI_EXTRACT_REPLACEMENT);

// Patch 3b: Manual Insert button (M.onclick) also attaches mediaFiles
const MANUAL_INSERT_TARGET = `else if(typeof ie.insertText=="function")try{if(await ie.insertText(fe))ra(M),M.textContent=Ve("card.inserted"),M.classList.add("insert-success"),M.disabled=!0,$("insert-success"),Un(()=>{document.dispatchEvent(new CustomEvent("mcp:tool-execution-complete",{detail:{result:fe,isFileAttachment:!1,fileName:"",skipAutoInsertCheck:!0}}))});else throw new Error("Adapter insertText method returned false")}`;

const MANUAL_INSERT_REPLACEMENT = `else if(typeof ie.insertText=="function")try{const _batchIns=M.getAttribute("data-mcp-wd-batch-insert")==="1";_batchIns&&M.removeAttribute("data-mcp-wd-batch-insert");if(await ie.insertText(fe,_batchIns?{source:"tool-result"}:void 0)){if(_mcpMediaFiles.length>0){if(typeof ie.attachMediaFiles=="function")await ie.attachMediaFiles(_mcpMediaFiles);else if(typeof ie.attachFile=="function")for(const _mf of _mcpMediaFiles)await ie.attachFile(_mf)}ra(M),M.textContent=Ve("card.inserted"),M.classList.add("insert-success"),M.disabled=!0,$("insert-success"),_batchIns||Un(()=>{document.dispatchEvent(new CustomEvent("mcp:tool-execution-complete",{detail:{result:fe,isFileAttachment:!1,fileName:"",skipAutoInsertCheck:!0}}))})}else throw new Error("Adapter insertText method returned false")}`;

replaceExact('Patch 3b (M.onclick manual insert attaches mediaFiles)', MANUAL_INSERT_TARGET, MANUAL_INSERT_REPLACEMENT);

// Patch 3c: Auto-delivery CustomEvent detail passes mediaFiles
const AUTO_EVENT_TARGET = `Un(()=>{document.dispatchEvent(new CustomEvent("mcp:tool-execution-complete",{detail:{result:ie,callId:u,functionName:d,skipAutoInsertCheck:!1,provenance:f,invocationId:h,originHref:s==null?void 0:s.originHref,turnSessionId:s==null?void 0:s.turnSessionId}}))})`;

const AUTO_EVENT_REPLACEMENT = `Un(()=>{document.dispatchEvent(new CustomEvent("mcp:tool-execution-complete",{detail:{result:ie,mediaFiles:_mcpMediaFiles,callId:u,functionName:d,skipAutoInsertCheck:!1,provenance:f,invocationId:h,originHref:s==null?void 0:s.originHref,turnSessionId:s==null?void 0:s.turnSessionId}}))})`;

replaceExact('Patch 3c (mcp:tool-execution-complete detail includes mediaFiles)', AUTO_EVENT_TARGET, AUTO_EVENT_REPLACEMENT);

// Patch 4: AutomationService.handleAutoInsert attaches r.mediaFiles after text insertion
const AUTO_INSERT_TARGET = `if(await S(r.result,{source:"tool-result"})){const _=typeof x.captureComposerSnapshot=="function"?x.captureComposerSnapshot():null;return m.autoSubmit&&!this.submitBatchComposerSnapshot&&!this.isComposerHeldByUserEdit()?this.submitBatchComposerSnapshot=_:m.autoSubmit&&N&&k&&_&&_.input===k.input&&_.href===k.href&&_.draft!==k.draft&&(this.submitBatchComposerSnapshot=_),ce.debug("[AutomationService] Text inserted successfully via auto insert"),!0}`;

const AUTO_INSERT_REPLACEMENT = `if(await S(r.result,{source:"tool-result"})){if(Array.isArray(r.mediaFiles)&&r.mediaFiles.length>0){if(typeof x.attachMediaFiles=="function")await x.attachMediaFiles(r.mediaFiles);else if(E)for(const _mf of r.mediaFiles)await E(_mf),await new Promise(_r=>setTimeout(_r,150))}const _=typeof x.captureComposerSnapshot=="function"?x.captureComposerSnapshot():null;return m.autoSubmit&&!this.submitBatchComposerSnapshot&&!this.isComposerHeldByUserEdit()?this.submitBatchComposerSnapshot=_:m.autoSubmit&&N&&k&&_&&_.input===k.input&&_.href===k.href&&_.draft!==k.draft&&(this.submitBatchComposerSnapshot=_),ce.debug("[AutomationService] Text inserted successfully via auto insert"),!0}`;

replaceExact('Patch 4 (AutomationService.handleAutoInsert mediaFiles injection)', AUTO_INSERT_TARGET, AUTO_INSERT_REPLACEMENT);

// Patch 5a: Gemini Web batch media injection (native paste -> <input type="file"> -> dragDropListener)
const GEMINI_ATTACH_TARGET = `async attachFile(e,n){var a;this.context.logger.debug(\`Attempting to attach file: \${e.name} (\${e.size} bytes, \${e.type})\`);try{if(!e||e.size===0)return this.emitExecutionFailed("attachFile","Invalid file: file is empty or null"),!1;if(!this.supportsFileUpload())return this.emitExecutionFailed("attachFile","File upload not supported on current page"),!1;if(!await this.injectFileDropListener())return this.emitExecutionFailed("attachFile","Failed to inject file drop listener"),!1;const u=await this.readFileAsDataURL(e);return window.postMessage({type:"MCP_DROP_FILE",fileName:e.name,fileType:e.type,fileSize:e.size,lastModified:e.lastModified,fileData:u},"*"),await this.checkFilePreview()`;

const GEMINI_ATTACH_REPLACEMENT = `countGeminiMediaCards(e){const n=e||document,o='.file-preview, .xap-filed-upload-preview, .attachment-preview, uploader-file-preview, [class*="file-preview"], [class*="image-preview"], [class*="attachment-preview"], [class*="upload-preview"], [data-test-id*="image-preview"], [data-test-id*="file-preview"], img[src^="blob:"], img[src^="data:"], img[src*="googleusercontent.com"]',l=Array.from(n.querySelectorAll(o)).filter(u=>{if(!u||!u.isConnected)return!1;if(u.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, .function-block"))return!1;const d=typeof window<"u"&&window.getComputedStyle?window.getComputedStyle(u):null;return d?d.display!=="none"&&d.visibility!=="hidden"&&d.opacity!=="0":!0}),u=[];for(const d of l)l.some(h=>h!==d&&h.contains(d))||u.push(d);return u.length}hasGeminiUploadSpinner(e){const n=e||document,o='mat-progress-spinner, mat-spinner, mat-progress-bar, [role="progressbar"], .mdc-circular-progress, .mdc-linear-progress, [aria-busy="true"], [class*="uploading"], [class*="upload-progress"], [class*="spinner"], [class*="loading-indicator"]';return Array.from(n.querySelectorAll(o)).some(l=>{if(!l||!l.isConnected)return!1;if(l.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, .function-block"))return!1;const u=typeof window<"u"&&window.getComputedStyle?window.getComputedStyle(l):null;return u?u.display!=="none"&&u.visibility!=="hidden"&&u.opacity!=="0":!0})}async attachMediaFiles(e){const n=(Array.isArray(e)?e:[e]).filter(Boolean);if(n.length===0)return!1;try{if(!this.supportsFileUpload())return this.emitExecutionFailed("attachFile","File upload not supported on current page"),!1;const o=this.resolveComposerContext(),l=(o==null?void 0:o.input)||this.findChatInputElement(),u=(o==null?void 0:o.root)||(l?this.resolveComposerRoot(l):document),d=this.countGeminiMediaCards(u),h=this.hasGeminiUploadSpinner(u),f=()=>this.countGeminiMediaCards(u)>d||!h&&this.hasGeminiUploadSpinner(u),b=async(x=420)=>{const S=Date.now()+x;for(;Date.now()<S;){if(f())return!0;await new Promise(T=>setTimeout(T,60))}return f()};let m=!1;if(l){try{l.focus()}catch{}try{const x=new DataTransfer;for(const T of n)x.items.add(T);const S=new ClipboardEvent("paste",{bubbles:!0,cancelable:!0,composed:!0,clipboardData:x});try{if(!S.clipboardData||!S.clipboardData.files||S.clipboardData.files.length===0){Object.defineProperty(S,"clipboardData",{value:x,configurable:!0})}}catch{}l.dispatchEvent(S),this.context.logger.debug(\`Dispatched paste event with \${n.length} file(s) to Gemini composer\`),m=await b(420)}catch(x){this.context.logger.debug(\`Gemini paste event failed: \${x}\`)}}if(!m){const x=u.querySelector('input[type="file"]')||document.querySelector('input[type="file"]');if(x)try{const S=new DataTransfer;for(const A of n)S.items.add(A);const T=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"files");T&&T.set?T.set.call(x,S.files):x.files=S.files,x.dispatchEvent(new Event("input",{bubbles:!0})),x.dispatchEvent(new Event("change",{bubbles:!0})),this.context.logger.debug(\`Fallback: injected \${n.length} file(s) via <input type="file"> on Gemini\`),m=await b(420)}catch(S){this.context.logger.debug(\`Gemini file input fallback failed: \${S}\`)}}if(!m&&await this.injectFileDropListener()){const x=[];for(const S of n)x.push({fileName:S.name,fileType:S.type,fileSize:S.size,lastModified:S.lastModified,fileData:await this.readFileAsDataURL(S)});window.postMessage({type:"MCP_DROP_FILE",files:x},"*"),this.context.logger.debug(\`Fallback: posted MCP_DROP_FILE batch (\${x.length}) on Gemini\`)}const _state={beforeCount:d,expectedNew:n.length,injectedAt:Date.now()};this._pendingMediaState=this._pendingMediaState?{beforeCount:this._pendingMediaState.beforeCount,expectedNew:this._pendingMediaState.expectedNew+_state.expectedNew,injectedAt:_state.injectedAt}:_state;for(const x of n)this.emitExecutionCompleted("attachFile",{fileName:x.name,fileType:x.type,fileSize:x.size},{success:!0,method:"geminiMedia"});return!0}catch(o){const l=o instanceof Error?o.message:String(o);return this.emitExecutionFailed("attachFile",l),!1}}async attachFile(e,n){var a;this.context.logger.debug(\`Attempting to attach file: \${e.name} (\${e.size} bytes, \${e.type})\`);try{if(!e||e.size===0)return this.emitExecutionFailed("attachFile","Invalid file: file is empty or null"),!1;if(!this.supportsFileUpload())return this.emitExecutionFailed("attachFile","File upload not supported on current page"),!1;if(!await this.injectFileDropListener())return this.emitExecutionFailed("attachFile","Failed to inject file drop listener"),!1;const u=await this.readFileAsDataURL(e);return window.postMessage({type:"MCP_DROP_FILE",fileName:e.name,fileType:e.type,fileSize:e.size,lastModified:e.lastModified,fileData:u},"*"),await this.checkFilePreview()`;

replaceExact('Patch 5a (GeminiAdapter media helpers + attachMediaFiles)', GEMINI_ATTACH_TARGET, GEMINI_ATTACH_REPLACEMENT);

// Patch 5b: GeminiAdapter.submitForm upload-readiness gate before clicking Send
const GEMINI_SUBMIT_TARGET = `const m=f,b=Date.now()+Math.max(0,(e==null?void 0:e.readinessTimeoutMs)??eP);let x=!1;for(;;){`;

const GEMINI_SUBMIT_REPLACEMENT = `const m=f,_pendingMedia=this._pendingMediaState;this._pendingMediaState=null;const _mediaGraceUntil=_pendingMedia?(_pendingMedia.injectedAt||Date.now())+350:0;let _mediaStableTicks=0;const b=Date.now()+Math.max(0,(e==null?void 0:e.readinessTimeoutMs)??(_pendingMedia?2e4:eP));let x=!1;for(;;){`;

replaceExact('Patch 5b-1 (GeminiAdapter.submitForm init _pendingMedia gate)', GEMINI_SUBMIT_TARGET, GEMINI_SUBMIT_REPLACEMENT);

const GEMINI_SUBMIT_LOOP_TARGET = `if(this.findVisibleStopControl(E))x=!0;else{x=!1;const k=this.findUsableSendControl(E);if(k){const N=this.getComposerChange(m);return N?this.abortSubmit(\`Composer changed before click (\${N})\`):e!=null&&e.canProceed&&!e.canProceed()?this.abortSubmit("Original composer changed before click"):(oh(void 0,(e==null?void 0:e.submissionKind)??"user"),k.click(),this.emitExecutionCompleted("submitForm",{formElement:((n=e==null?void 0:e.formElement)==null?void 0:n.tagName)||"unknown"},{success:!0,method:"send-control.click",control:this.describeControl(k)}),this.context.logger.debug("Gemini send control clicked"),!0)}}`;

const GEMINI_SUBMIT_LOOP_REPLACEMENT = `if(this.findVisibleStopControl(E))x=!0,_mediaStableTicks=0;else{x=!1;const _now=Date.now(),_cards=_pendingMedia?this.countGeminiMediaCards(E):0,_spin=_pendingMedia?this.hasGeminiUploadSpinner(E):!1,_elapsed=_pendingMedia?_now-(_pendingMedia.injectedAt||_now):0,_cardsOk=!_pendingMedia||_cards>=_pendingMedia.beforeCount+_pendingMedia.expectedNew||_elapsed>=2500&&_cards>_pendingMedia.beforeCount,k=this.findUsableSendControl(E);if(_pendingMedia){if(_now>=_mediaGraceUntil&&_cardsOk&&!_spin&&k){if(++_mediaStableTicks>=2){const N=this.getComposerChange(m);return N?this.abortSubmit(\`Composer changed before click (\${N})\`):e!=null&&e.canProceed&&!e.canProceed()?this.abortSubmit("Original composer changed before click"):(oh(void 0,(e==null?void 0:e.submissionKind)??"user"),k.click(),window.__mcpWatchdog&&window.__mcpWatchdog.markActivity("submit"),this.emitExecutionCompleted("submitForm",{formElement:((n=e==null?void 0:e.formElement)==null?void 0:n.tagName)||"unknown"},{success:!0,method:"send-control.click",control:this.describeControl(k)}),this.context.logger.debug("Gemini send control clicked after media upload ready"),!0)}}else _mediaStableTicks=0}else if(k){const N=this.getComposerChange(m);return N?this.abortSubmit(\`Composer changed before click (\${N})\`):e!=null&&e.canProceed&&!e.canProceed()?this.abortSubmit("Original composer changed before click"):(oh(void 0,(e==null?void 0:e.submissionKind)??"user"),k.click(),window.__mcpWatchdog&&window.__mcpWatchdog.markActivity("submit"),this.emitExecutionCompleted("submitForm",{formElement:((n=e==null?void 0:e.formElement)==null?void 0:n.tagName)||"unknown"},{success:!0,method:"send-control.click",control:this.describeControl(k)}),this.context.logger.debug("Gemini send control clicked"),!0)}}`;

replaceExact('Patch 5b-2 (GeminiAdapter.submitForm media readiness loop)', GEMINI_SUBMIT_LOOP_TARGET, GEMINI_SUBMIT_LOOP_REPLACEMENT);

// Patch 6a: Plan B-2 - Strengthen AI Studio Build AistudioTurnGate (plain Enter + broader Send/Run button selectors)
const TURN_GATE_TARGET = `rM=o=>{if(!Qn())return;const r=o.ctrlKey&&!o.metaKey||o.metaKey&&!o.ctrlKey;if(o.key!=="Enter"||!r||o.shiftKey||o.altKey||o.isComposing||o.keyCode===229)return;const e=o.target instanceof Element?o.target:null;e!=null&&e.closest(".monaco-editor")||e!=null&&e.closest('ms-code-assistant-chat, ms-applet-generator-form, ms-autocomplete-textarea, [role="textbox"][contenteditable], textarea')&&od()},iM=o=>{if(!Qn())return;const r=o.target instanceof Element?o.target:null;if(!(r==null?void 0:r.closest("ms-code-assistant-chat, ms-applet-generator-form")))return;const n=r==null?void 0:r.closest('button.send-button, button[aria-label="Send" i], button[aria-label="Build" i], button[aria-label="发送" i], button[aria-label="提交" i], button[type="submit"]');if(!(n instanceof HTMLButtonElement)||n.disabled||n.getAttribute("aria-disabled")==="true"||n.classList.contains("disabled")||n.classList.contains("mat-mdc-button-disabled"))return;const a=(n.getAttribute("aria-label")||"").trim(),s=(n.textContent||"").trim();Ex.test(a)||Ex.test(s)||od()},oM=()=>{`;

const TURN_GATE_REPLACEMENT = `rM=o=>{if(!Qn())return;const r=o.ctrlKey&&!o.metaKey||o.metaKey&&!o.ctrlKey,p=!o.ctrlKey&&!o.metaKey;if(o.key!=="Enter"||(!r&&!p)||o.shiftKey||o.altKey||o.isComposing||o.keyCode===229)return;const e=o.target instanceof Element?o.target:null;e!=null&&e.closest(".monaco-editor")||e!=null&&e.closest('ms-code-assistant-chat, ms-applet-generator-form, ms-autocomplete-textarea, [role="textbox"][contenteditable], textarea')&&(od(),window.__mcpWatchdog&&window.__mcpWatchdog.markActivity("user-send"))},iM=o=>{if(!Qn())return;const r=o.target instanceof Element?o.target:null;if(!(r==null?void 0:r.closest("ms-code-assistant-chat, ms-applet-generator-form")))return;const n=r==null?void 0:r.closest('button.send-button, ms-run-button button, button[aria-label="Send" i], button[aria-label="Build" i], button[aria-label="Run" i], button[aria-label="Submit" i], button[aria-label="发送" i], button[aria-label="提交" i], button[aria-label="运行" i], button[type="submit"]');if(!(n instanceof HTMLButtonElement)||n.disabled||n.getAttribute("aria-disabled")==="true"||n.classList.contains("disabled")||n.classList.contains("mat-mdc-button-disabled"))return;const a=(n.getAttribute("aria-label")||"").trim(),s=(n.textContent||"").trim();Ex.test(a)||Ex.test(s)||(od(),window.__mcpWatchdog&&window.__mcpWatchdog.markActivity("user-send"))},oM=()=>{`;

replaceExact('Patch 6a (Plan B-2 AistudioTurnGate Enter & button sync)', TURN_GATE_TARGET, TURN_GATE_REPLACEMENT);

// Patch 6b: Plan B-1 - Authorize watchdog rescue clicks inside .execute-button onclick
const EXEC_BTN_TARGET = `f.onclick=async E=>{const A=o.closest(".function-block"),k=ho(A),N=$e()?f.getAttribute("data-mcp-gemini-invocation-id"):null;N&&f.removeAttribute("data-mcp-gemini-invocation-id");const j=$e()?!!N:E?E.isTrusted===!1:!1;if(!j&&A){A.setAttribute("data-mcp-manual-executed","1");const $=A.getAttribute("data-block-id"),H=$e()?j0(A,s):null;($||H)&&document.dispatchEvent(new CustomEvent("mcp:cancel-auto-execute",{detail:{blockId:$,geminiLogicalKey:H}}))}`;

const EXEC_BTN_REPLACEMENT = `f.onclick=async E=>{const A=o.closest(".function-block"),k=ho(A),N=$e()?f.getAttribute("data-mcp-gemini-invocation-id"):null;N&&f.removeAttribute("data-mcp-gemini-invocation-id");const _wd=f.getAttribute("data-mcp-watchdog-exec")==="1";_wd&&f.removeAttribute("data-mcp-watchdog-exec");const j=_wd?!1:$e()?!!N:E?E.isTrusted===!1:!1;window.__mcpWatchdog&&window.__mcpWatchdog.markActivity(_wd?"watchdog-exec":"tool-exec");if(!j&&!_wd&&A){A.setAttribute("data-mcp-manual-executed","1");const $=A.getAttribute("data-block-id"),H=$e()?j0(A,s):null;($||H)&&document.dispatchEvent(new CustomEvent("mcp:cancel-auto-execute",{detail:{blockId:$,geminiLogicalKey:H}}))}`;

replaceExact('Patch 6b (Plan B-1 execute-button watchdog click authorization)', EXEC_BTN_TARGET, EXEC_BTN_REPLACEMENT);

// Patch 6b-2: Do NOT set skipAutoDelivery=true when watchdog rescued execution on AI Studio Build / Gemini
const SKIP_DELIVERY_TARGET = `const H=typeof window<"u"?window.location.href:"",Q=un(),ie=_e(),fe=$e()&&!lh(A)||Qn()&&!If(A),`;
const SKIP_DELIVERY_REPLACEMENT = `const H=typeof window<"u"?window.location.href:"",Q=un(),ie=_e(),fe=_wd?!1:$e()&&!lh(A)||Qn()&&!If(A),`;
replaceExact('Patch 6b-2 (Plan B-1 allow auto-delivery for watchdog executions)', SKIP_DELIVERY_TARGET, SKIP_DELIVERY_REPLACEMENT);

// Patch 6b-3: Fix upstream _d() so AI Studio Build's in-app '+' new-chat header "Cancel" button never blocks submitForm/cP/uP or falsifies isPageBusy
const STOP_DETECT_TARGET = `_d=o=>{const r=o??document.querySelector(Mc)??document;for(const e of r.querySelectorAll("button")){if(!e.isConnected||e.hidden||e.closest("[hidden]"))continue;const n=window.getComputedStyle(e);if(n.display==="none"||n.visibility==="hidden"||n.visibility==="collapse")continue;const a=(e.getAttribute("aria-label")||"").trim(),s=(e.textContent||"").trim();if(Ic.test(a)||Ic.test(s)||e.classList.contains("stop-button")||e.classList.contains("stop-generating"))return!0}return!1}`;
const STOP_DETECT_REPLACEMENT = `_d=o=>{const r=o??document.querySelector(Mc)??document;const sc=(r&&r.querySelector&&r.querySelector(".input-container, .prompt-box-container, ms-prompt-box, footer"))||r;for(const e of sc.querySelectorAll("button")){if(!e.isConnected||e.hidden||e.closest("[hidden]"))continue;if(e.closest('mat-dialog-container, [role="dialog"], .cdk-overlay-pane, header, .chat-header, #mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar, .function-block'))continue;const n=window.getComputedStyle(e);if(n.display==="none"||n.visibility==="hidden"||n.visibility==="collapse")continue;const a=(e.getAttribute("aria-label")||"").trim(),s=(e.textContent||"").trim();if(e.classList.contains("stop-button")||e.classList.contains("stop-generating")||/^(?:stop|停止|中止)/i.test(a)||/^(?:stop|停止|中止)/i.test(s)||/stop\\s*generat|cancel\\s*generat|停止生成|中止生成/i.test(a+" "+s))return!0}return!1}`;
replaceExact('Patch 6b-3 (Fix _d stop detector to ignore in-app new-chat header Cancel button)', STOP_DETECT_TARGET, STOP_DETECT_REPLACEMENT);

// Patch 6c: Plan B-1 + B-3 + B-4 - Global Autonomous Watchdog (orphaned cards, stuck results, 5-min idle alert)
const FM_INIT_TARGET = `const Fm=()=>{if(typeof window>"u"||typeof document>"u"){Bt.debug("Function Call Renderer: Not running in a browser environment.");return}xR(),kM(),oM(),b2(),T2(),HO(),X.useCodeMirrorExtraction&&SR(),Hs(),X.function_result_selector&&X.function_result_selector.length>0&&Um(),dR(),ug(),X.function_result_selector&&X.function_result_selector.length>0&&yR(),gC(),Bt.debug("Function call renderer initialized with improved parameter extraction and streaming support.")}`;

const WATCHDOG_HELPER = `const __mcpInitWatchdog=()=>{
  if(typeof window<"u"&&window.__mcpWatchdog)return;
  const STOP_RE=/\\bstop\\b|cancel\\s*generat|停止|中止/i;
  const TOOL_NAME_RE=/^(?:webcodex\\.[a-z0-9_]+|browser_[a-z0-9_]+|get_tool_schema|tool_lookup)$/;
  const SEND_SEL='button.send-button, ms-run-button button, button[aria-label*="Send" i], button[aria-label*="Run" i], button[aria-label*="Build" i], button[aria-label*="Submit" i], button[aria-label*="发送" i], button[aria-label*="提交" i], button[aria-label*="运行" i], button[type="submit"]';
  const TITLE_PREFIX="[⚠ 空闲5m] ";
  const IDLE_ALERT_MS=5*60*1e3;
  const _hasStructuredToolResult=(txt)=>{
    const s=String(txt||"");
    if(!s.includes("<function_result"))return!1;
    if(/<function_result\\s+[^>]*call_id\\s*=/i.test(s))return!0;
    if(s.includes('"function_call_start"')||s.includes("WEBCODEX RULES")||s.includes("UNIVERSAL_ENGINEERING_RULES")||s.includes("Available tools"))return!1;
    return /<function_result\\b[^>]*>[\\s\\S]{1,}/i.test(s);
  };
  const SS_KEY="mcp_wd_rescued_v3";
  const firstSeen=new WeakMap();
  const firstSeenInsert=new WeakMap();
  const firstSeenMalformed=new WeakMap();
  let lastHref=location.href;
  let lastActivityAt=Date.now();
  let lastEvent="init";
  let hasSessionActivity=!1;
  let idleNotified=!1;
  let origTitle=null;
  let rescuedCards=0;
  let rescuedInserts=0;
  let rescuedSubmits=0;
  let rescuedFormatNudges=0;
  let consecutiveFormatNudges=0;
  let prunedPanels=0;
  let rescueRunning=!1;
  let stuckSig="";
  let stuckSince=0;
  const rescuedSigs=new Set();

  const loadPersistedKeys=()=>{
    try{
      const raw=sessionStorage.getItem(SS_KEY);
      const arr=raw?JSON.parse(raw):[];
      return new Set(Array.isArray(arr)?arr.slice(-100):[]);
    }catch{return new Set()}
  };
  const persistedKeys=loadPersistedKeys();
  const rememberKey=(k)=>{
    persistedKeys.add(k);
    try{sessionStorage.setItem(SS_KEY,JSON.stringify(Array.from(persistedKeys).slice(-100)));}catch{}
  };

  const restoreTitle=()=>{
    try{
      if(origTitle!==null&&document.title.startsWith(TITLE_PREFIX)){
        document.title=document.title.slice(TITLE_PREFIX.length);
      }
      origTitle=null;
    }catch{}
  };

  const removeBanner=()=>{
    try{const el=document.getElementById("mcp-watchdog-idle-banner");el&&el.remove();}catch{}
    restoreTitle();
  };

  const showIdleAlert=()=>{
    idleNotified=!0;
    try{
      if(!document.title.startsWith(TITLE_PREFIX)){origTitle=document.title;document.title=TITLE_PREFIX+document.title;}
    }catch{}
    try{
      if(typeof Notification==="function"&&Notification.permission==="granted"){
        new Notification("MCP 自动运行已停顿",{body:"页面超过 5 分钟无新工具调用或生成活动，请检查 AI 回复或限流提示。"});
      }
    }catch{}
    try{
      if(!document.getElementById("mcp-watchdog-idle-banner")&&document.body){
        const box=document.createElement("div");
        box.id="mcp-watchdog-idle-banner";
        box.style.cssText="position:fixed;top:16px;right:16px;z-index:2147483640;max-width:360px;padding:12px 14px;border-radius:10px;background:#1f2937;color:#f9fafb;border:1px solid #f59e0b;box-shadow:0 8px 24px rgba(0,0,0,0.35);font-family:system-ui,-apple-system,sans-serif;font-size:13px;line-height:1.45;";
        const msg=document.createElement("div");
        msg.textContent="⚠ MCP 自动运行已静默停顿超过 5 分钟（无待执行卡片、无生成中），请检查 AI 回复或错误提示。";
        const row=document.createElement("div");
        row.style.cssText="display:flex;gap:8px;justify-content:flex-end;margin-top:10px;";
        if(typeof Notification==="function"&&Notification.permission==="default"){
          const permBtn=document.createElement("button");
          permBtn.textContent="开启系统通知";
          permBtn.style.cssText="padding:4px 10px;border-radius:6px;border:1px solid #6b7280;background:#374151;color:#f9fafb;cursor:pointer;font-size:12px;";
          permBtn.onclick=()=>{try{Notification.requestPermission();}catch{}permBtn.remove();};
          row.appendChild(permBtn);
        }
        const okBtn=document.createElement("button");
        okBtn.textContent="知道了";
        okBtn.style.cssText="padding:4px 10px;border-radius:6px;border:none;background:#f59e0b;color:#111827;font-weight:600;cursor:pointer;font-size:12px;";
        okBtn.onclick=()=>removeBanner();
        row.appendChild(okBtn);
        box.appendChild(msg);
        box.appendChild(row);
        document.body.appendChild(box);
      }
    }catch{}
    console.warn("[MCP Watchdog] Plan B-4: session idle > 5m with no pending actions; alert shown");
  };

  const resetSession=(reason="new-chat")=>{
    lastActivityAt=Date.now();
    lastEvent=reason;
    hasSessionActivity=!1;
    consecutiveFormatNudges=0;
    stuckSig="";
    stuckSince=0;
    if(idleNotified){idleNotified=!1;removeBanner();}
  };

  const markActivity=(reason="activity")=>{
    lastActivityAt=Date.now();
    lastEvent=reason;
    hasSessionActivity=!0;
    if(reason==="tool-exec"||reason==="watchdog-exec"||reason==="tool-complete"||reason==="user-send"){
      consecutiveFormatNudges=0;
    }
    if(idleNotified){idleNotified=!1;removeBanner();}
  };

  const isVisible=(el)=>{
    if(!el||!el.isConnected||el.hidden||el.closest("[hidden]"))return!1;
    try{
      const st=window.getComputedStyle(el);
      return st.display!=="none"&&st.visibility!=="hidden"&&st.visibility!=="collapse"&&st.opacity!=="0";
    }catch{return!0}
  };

  const isPageBusy=()=>{
    if(rescueRunning)return!0;
    if((window.__mcpExecPending||0)>0)return!0;
    if((window.__mcpAutoExecScheduled||0)>0)return!0;
    if(document.querySelector(".function-block.exec-running"))return!0;
    const loaders=document.querySelectorAll(".function-results-loading");
    for(const l of loaders)if(isVisible(l))return!0;
    try{
      if(pr())return!!_d();
      if(Ir()){
        const chatRoot=document.querySelector("ms-prompt-box, .prompt-box-container, footer")||document;
        const stops=chatRoot.querySelectorAll('ms-run-button button, button.stop-button, button.stop-generating, button[aria-label*="Stop" i], button[aria-label*="停止" i]');
        for(const s of stops){
          if(!isVisible(s))continue;
          const lbl=((s.getAttribute("aria-label")||"")+" "+(s.textContent||"")).trim();
          if(STOP_RE.test(lbl)||s.classList.contains("stop-button")||s.classList.contains("stop-generating"))return!0;
        }
      }
      if($e()){
        const stops=document.querySelectorAll('button.stop-button, button[aria-label*="Stop" i], button[aria-label*="停止" i], [data-test-id*="stop"]');
        for(const s of stops)if(isVisible(s))return!0;
      }
    }catch{}
    return!1;
  };

  const getAutoState=()=>{
    try{
      if(typeof an!=="undefined"&&an&&typeof an.getState==="function"){
        const st=an.getState();
        if(st&&st.mcpEnabled===!1)return null;
        if(window.__mcpAutomationState)return window.__mcpAutomationState;
        if(st&&st.preferences)return st.preferences;
      }
    }catch{}
    return window.__mcpAutomationState||null;
  };

  const getMainChatRoot=()=>{
    try{
      return document.querySelector("ms-code-assistant-chat, ms-autoscroll-container, chat-window")||document;
    }catch{return document}
  };

  // O(N) boundary helper: find the latest submitted result / user-turn element once per tick
  const getBoundaryInfo=(root)=>{
    const boundaries=Array.from(root.querySelectorAll('.function-result-container, [data-turn-role="user"], user-query, .user-prompt-container')).filter(el=>el.isConnected);
    const results=boundaries.filter(el=>el.classList.contains("function-result-container"));
    const lastBoundary=boundaries.length>0?boundaries[boundaries.length-1]:null;
    return {boundaries,results,lastBoundary,resultCount:results.length};
  };

  const isAfterBoundary=(el,lastBoundary)=>{
    if(!lastBoundary)return!0;
    if(el===lastBoundary)return!1;
    return (lastBoundary.compareDocumentPosition(el)&Node.DOCUMENT_POSITION_FOLLOWING)!==0;
  };

  const isKnownToolName=(name)=>{
    if(typeof name!=="string")return!1;
    const n=name.trim();
    if(!n)return!1;
    if(TOOL_NAME_RE.test(n))return!0;
    const avail=window.__mcpAvailableToolNames;
    return Array.isArray(avail)&&avail.includes(n);
  };

  // Plan B-5 detector: identify malformed tool call code blocks (e.g. {"tool":"webcodex.read_files","args":{...}} or broken function_call_start)
  const detectMalformedToolCall=(preEl)=>{
    if(!preEl||!preEl.isConnected)return null;
    if(preEl.closest(".function-block, .function-results-panel, .function-result-container, .system-message-container, .monaco-editor, #mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar"))return null;
    const codeNode=preEl.querySelector("code")||preEl;
    const raw=(codeNode.textContent||"").trim();
    if(raw.length<15||raw.length>32000)return null;

    // Signature A: broken/unclosed MCP JSONL protocol block or angle-bracket drift (<<<function_call_start>>>)
    if(raw.includes('"function_call_start"')||raw.includes("<<<function_call_start>>>")||raw.includes("<<<call:")){
      return {kind:"broken_jsonl",toolName:"(jsonl)",snippet:raw.slice(0,120)};
    }

    // Signature B: wrong JSON wrapper like {"tool":"webcodex.read_files","args":{...}},
    // {"name":"...","arguments":{...}}, or fenced JSON array [{"name":"...","arguments":{...}}]
    const candidates=[];
    if((raw.startsWith("{")&&raw.endsWith("}"))||(raw.startsWith("[")&&raw.endsWith("]"))){
      candidates.push(raw);
    }else if(raw.includes("{")){
      for(const line of raw.split(/\\r?\\n/)){
        const t=line.trim();
        if((t.startsWith("{")&&t.endsWith("}"))||(t.startsWith("[")&&t.endsWith("]")))candidates.push(t);
      }
    }
    for(const cand of candidates.slice(0,8)){
      try{
        const parsed=JSON.parse(cand);
        const objs=Array.isArray(parsed)?parsed.slice(0,6):[parsed];
        for(const obj of objs){
          if(!obj||typeof obj!=="object"||Array.isArray(obj))continue;
          if(obj.type==="function_call_start"||obj.type==="function_call_end"||obj.type==="parameter"||obj.type==="description")continue;
          const toolName=obj.tool||obj.tool_name||obj.function||obj.function_name||obj.name;
          const hasArgs=("args" in obj)||("arguments" in obj)||("params" in obj)||("parameters" in obj)||("input" in obj)||obj.type==="tool_call"||obj.type==="function_call";
          if(hasArgs&&isKnownToolName(toolName)){
            return {kind:"wrong_json_wrapper",toolName:String(toolName).trim(),snippet:cand.slice(0,120)};
          }
        }
      }catch{}
    }
    return null;
  };

  // Lightweight memory slimming: trim large duplicate .result-pre DOM inside old already-submitted cards (keep latest 3 turns untouched)
  const pruneOldResultPanels=(root,results)=>{
    try{
      if(!results||results.length<=3)return;
      const cutoff=results[results.length-3];
      const panels=root.querySelectorAll(".function-results-panel");
      for(const p of panels){
        if(!p.isConnected||p.getAttribute("data-mcp-wd-pruned")==="1")continue;
        if((p.compareDocumentPosition(cutoff)&Node.DOCUMENT_POSITION_FOLLOWING)===0)continue;
        const pre=p.querySelector(".result-pre");
        if(pre&&pre.textContent&&pre.textContent.length>400){
          pre.textContent="[Archived by Watchdog - already submitted to chat]";
          p.setAttribute("data-mcp-wd-pruned","1");
          prunedPanels++;
        }
      }
    }catch{}
  };

  const cardFingerprint=(block,resultCount,idxInTurn)=>{
    const txt=(block.textContent||"").replace(/\\s+/g," ").trim().slice(0,120);
    return location.pathname+"::r"+resultCount+"::i"+idxInTurn+"::"+txt;
  };

  const waitCardDone=(block,timeoutMs=125e3)=>new Promise(resolve=>{
    const start=Date.now();
    const timer=setInterval(()=>{
      if(!block.isConnected||block.classList.contains("exec-success")||block.classList.contains("exec-error")||Date.now()-start>=timeoutMs){
        clearInterval(timer);
        resolve();
      }
    },180);
  });

  const readComposerInfo=()=>{
    try{
      let input=null;
      if(pr())input=xa();
      else if(Ir())input=yo();
      else if($e())input=document.querySelector('rich-textarea .ql-editor, [role="textbox"][contenteditable="true"], textarea');
      if(!input||!input.isConnected)return{input:null,text:"",hasToolResultChip:!1,chipCount:0};
      const text=(input instanceof HTMLTextAreaElement||input instanceof HTMLInputElement?input.value:input.innerText||input.textContent||"")||"";
      let hasToolResultChip=!1,chipCount=0;
      try{
        if(ve&&typeof ve.hasPendingChips==="function"&&ve.hasPendingChips()){
          const srcs=typeof ve.pendingChipSources==="function"?ve.pendingChipSources():[];
          chipCount=srcs.length;
          hasToolResultChip=srcs.includes("tool-result");
        }
      }catch{}
      return{input,text,hasToolResultChip,chipCount};
    }catch{return{input:null,text:"",hasToolResultChip:!1,chipCount:0}}
  };

  const tick=async()=>{
    try{
      if(!Gw())return;
      if(location.href!==lastHref){
        const prev=lastHref;
        lastHref=location.href;
        const _sameAppsFlow=prev.includes("/apps")&&lastHref.includes("/apps");
        const _sameGeminiFlow=prev.includes("/app")&&lastHref.includes("/app/");
        const _recentDispatch=(Date.now()-lastActivityAt<180000)&&(lastEvent==="supervisor-dispatch"||lastEvent==="user-send"||lastEvent==="submit");
        if(!_sameAppsFlow&&!_sameGeminiFlow&&!_recentDispatch){
          hasSessionActivity=!1;
          idleNotified=!1;
          consecutiveFormatNudges=0;
          stuckSig="";
          stuckSince=0;
          removeBanner();
        }
      }
      const chatRoot=getMainChatRoot();
      const {results,lastBoundary,resultCount}=getBoundaryInfo(chatRoot);
      const blocks=Array.from(chatRoot.querySelectorAll(".function-block")).filter(b=>b.isConnected);
      const now=Date.now();
      for(const b of blocks){
        if(!firstSeen.has(b))firstSeen.set(b,now);
      }
      pruneOldResultPanels(chatRoot,results);

      const autoState=getAutoState();
      if(!autoState)return;
      if(isPageBusy()){
        lastActivityAt=now;
        stuckSig="";stuckSince=0;
        return;
      }

      const tailBlocks=blocks.filter(b=>isAfterBoundary(b,lastBoundary));
      const canResumeTail=hasSessionActivity||resultCount>0;

      // Plan B-1: Rescue orphaned unexecuted .function-block(s) in the latest turn (O(N) + post-F5 mid-loop resume)
      if(autoState.autoExecute&&tailBlocks.length>0&&canResumeTail){
        const dwellMs=Math.max(12e3,((autoState.autoExecuteDelay||2)*1e3)+1e4);
        const eligible=[];
        let idxInTurn=0;
        for(const b of tailBlocks){
          if(b.getAttribute("data-mcp-watchdog-rescued")==="1")continue;
          if(b.getAttribute("data-mcp-manual-executed")==="1")continue;
          if(b.classList.contains("exec-running")||b.classList.contains("exec-success")||b.classList.contains("exec-error"))continue;
          const seenAt=firstSeen.get(b)||now;
          if(now-seenAt<dwellMs)continue;
          const btn=b.querySelector(".execute-button");
          if(!btn||btn.disabled||!isVisible(btn))continue;
          const fp=cardFingerprint(b,resultCount,idxInTurn++);
          if(persistedKeys.has(fp))continue;
          eligible.push({block:b,btn,fp});
        }
        if(eligible.length>0){
          rescueRunning=!0;
          hasSessionActivity=!0;
          lastActivityAt=now;
          lastEvent="plan-b1-rescue";
          window.__mcpExecPending=(window.__mcpExecPending||0)+eligible.length;
          console.warn("[MCP Watchdog] Plan B-1: rescuing "+eligible.length+" stalled tail card(s)",eligible.map(x=>x.block.getAttribute("data-block-id")||x.fp.slice(-40)));
          try{
            for(const item of eligible){
              try{
                if(!item.block.isConnected||item.block.classList.contains("exec-success")||item.block.classList.contains("exec-error")||item.btn.disabled){
                  continue;
                }
                item.block.setAttribute("data-mcp-watchdog-rescued","1");
                rememberKey(item.fp);
                item.btn.setAttribute("data-mcp-watchdog-exec","1");
                rescuedCards++;
                lastActivityAt=Date.now();
                item.btn.click();
                await waitCardDone(item.block);
              }finally{
                window.__mcpExecPending=Math.max(0,(window.__mcpExecPending||1)-1);
              }
            }
          }finally{
            rescueRunning=!1;
          }
          return;
        }
      }

      // Plan B-1.5: Batch-insert un-inserted tool results ([直接插入]) together into ONE combined message
      if(autoState.autoInsert){
        const insBtns=Array.from(chatRoot.querySelectorAll(".insert-result-button")).filter(b=>b.isConnected&&isAfterBoundary(b,lastBoundary));
        for(const ib of insBtns){
          if(!firstSeenInsert.has(ib))firstSeenInsert.set(ib,now);
        }
        const insertDwellMs=Math.max(10e3,((autoState.autoInsertDelay||2)*1e3)+8e3);
        const pendingIns=[];
        for(const ib of insBtns){
          if(ib.disabled||ib.classList.contains("insert-success")||ib.getAttribute("data-mcp-wd-inserted")==="1")continue;
          if(!isVisible(ib))continue;
          const seenAt=firstSeenInsert.get(ib)||now;
          if(now-seenAt<insertDwellMs)continue;
          pendingIns.push(ib);
        }
        if(pendingIns.length>0){
          rescueRunning=!0;
          hasSessionActivity=!0;
          lastActivityAt=now;
          lastEvent="plan-b1.5-insert";
          window.__mcpExecPending=(window.__mcpExecPending||0)+1;
          console.warn("[MCP Watchdog] Plan B-1.5: batch-inserting "+pendingIns.length+" un-inserted result(s) into ONE message");
          try{
            for(const ib of pendingIns){
              if(!ib.isConnected||ib.disabled||ib.classList.contains("insert-success"))continue;
              ib.setAttribute("data-mcp-wd-inserted","1");
              ib.setAttribute("data-mcp-wd-batch-insert","1");
              rescuedInserts++;
              ib.click();
              await new Promise(r=>setTimeout(r,260));
            }
            if(autoState.autoSubmit){
              await new Promise(r=>setTimeout(r,300));
              const st=Ye&&typeof Ye.getCurrentAdapterState==="function"?await Ye.getCurrentAdapterState():null;
              const adapter=st&&st.plugin;
              if(adapter&&typeof adapter.submitForm==="function"){
                if(Qn())try{od();}catch{}
                const ok=await adapter.submitForm({submissionKind:"auto",canProceed:()=>!0});
                if(ok){rescuedSubmits++;lastActivityAt=Date.now();}
              }
            }
          }finally{
            window.__mcpExecPending=Math.max(0,(window.__mcpExecPending||1)-1);
            rescueRunning=!1;
          }
          return;
        }
      }

      // Plan B-3: Rescue <function_result> stuck in composer / chip bar (exclude MCP instructions text/chips)
      const comp=readComposerInfo();
      if(autoState.autoSubmit){
        const hasResult=comp.hasToolResultChip||_hasStructuredToolResult(comp.text);
        if(hasResult&&comp.input){
          const root=typeof __mcpGetAIStudioComposerRoot==="function"&&Ir()?__mcpGetAIStudioComposerRoot(comp.input):document;
          const uploading=typeof __mcpHasAIStudioUploadSpinner==="function"&&Ir()?__mcpHasAIStudioUploadSpinner(root):!1;
          if(!uploading){
            const sig=comp.text.slice(0,120)+":"+comp.text.length+":"+comp.chipCount;
            if(sig!==stuckSig){stuckSig=sig;stuckSince=now;}
            const submitDwellMs=Math.max(15e3,((autoState.autoSubmitDelay||2)*1e3)+12e3);
            if(now-stuckSince>=submitDwellMs&&!rescuedSigs.has(sig)){
              rescuedSigs.add(sig);
              if(rescuedSigs.size>30){rescuedSigs.clear();rescuedSigs.add(sig);}
              const st=Ye&&typeof Ye.getCurrentAdapterState==="function"?await Ye.getCurrentAdapterState():null;
              const adapter=st&&st.plugin;
              if(adapter&&typeof adapter.submitForm==="function"){
                rescuedSubmits++;
                hasSessionActivity=!0;
                lastActivityAt=now;
                lastEvent="plan-b3-submit";
                console.warn("[MCP Watchdog] Plan B-3: rescuing stuck <function_result> in composer");
                if(Qn())try{od();}catch{}
                await adapter.submitForm({submissionKind:"auto",canProceed:()=>!0});
                stuckSig="";stuckSince=0;
                return;
              }
            }
          }
        }else{stuckSig="";stuckSince=0;}
      }

      // Plan B-5: Auto-correct malformed tool calls (e.g. {"tool":"webcodex.read_files","args":{...}} or broken function_call_start)
      if(autoState.autoExecute&&autoState.autoSubmit&&canResumeTail&&tailBlocks.length===0&&consecutiveFormatNudges<2&&!comp.hasToolResultChip&&comp.text.trim().length===0){
        const pres=Array.from(chatRoot.querySelectorAll("pre")).filter(p=>p.isConnected&&isAfterBoundary(p,lastBoundary));
        const dwellMs=Math.max(12e3,((autoState.autoExecuteDelay||2)*1e3)+1e4);
        for(const p of pres){
          if(p.getAttribute("data-mcp-wd-fmt-nudged")==="1")continue;
          const bad=detectMalformedToolCall(p);
          if(!bad)continue;
          if(!firstSeenMalformed.has(p))firstSeenMalformed.set(p,now);
          const seenAt=firstSeenMalformed.get(p)||now;
          if(now-seenAt<dwellMs)continue;
          const fp=location.pathname+"::fmt::r"+resultCount+"::"+bad.toolName+"::"+bad.snippet;
          if(persistedKeys.has(fp))continue;
          const st=Ye&&typeof Ye.getCurrentAdapterState==="function"?await Ye.getCurrentAdapterState():null;
          const adapter=st&&st.plugin;
          if(adapter&&typeof adapter.insertText==="function"&&typeof adapter.submitForm==="function"){
            rescueRunning=!0;
            p.setAttribute("data-mcp-wd-fmt-nudged","1");
            rememberKey(fp);
            rescuedFormatNudges++;
            consecutiveFormatNudges++;
            hasSessionActivity=!0;
            lastActivityAt=now;
            lastEvent="plan-b5-format-nudge";
            console.warn("[MCP Watchdog] Plan B-5: detected malformed tool call ("+bad.kind+": "+bad.toolName+"), sending format correction nudge");
            const nudgeMsg='[MCP 格式自动纠偏] 上一条工具调用格式错误（扩展不识别 {"tool":...,"args":...} 或未闭合的 JSONL）。请立即严格按以下 JSONL 协议重新发出刚才的 '+bad.toolName+' 调用，不要改任务逻辑：\\n\`\`\`jsonl\\n{"type": "function_call_start", "name": "TOOL_NAME", "call_id": 1}\\n{"type": "description", "text": "one line reason"}\\n{"type": "parameter", "key": "PARAM", "value": "VALUE"}\\n{"type": "function_call_end", "call_id": 1}\\n\`\`\`';
            try{
              const insOk=await adapter.insertText(nudgeMsg);
              if(insOk){
                await new Promise(r=>setTimeout(r,250));
                if(Qn())try{od();}catch{}
                await adapter.submitForm({submissionKind:"auto",canProceed:()=>!0});
                lastActivityAt=Date.now();
              }
            }finally{
              rescueRunning=!1;
            }
            return;
          }
        }
      }

      // Plan B-4: True stall alert after 5 minutes of inactivity in an active autonomous session (never fire on fresh 0-turn tab)
      if(hasSessionActivity&&(resultCount>0||blocks.length>0)&&autoState.autoExecute&&!idleNotified&&now-lastActivityAt>=IDLE_ALERT_MS){
        showIdleAlert();
      }
    }catch(err){console.warn("[MCP Watchdog] tick error:",err);}
  };

  document.addEventListener("mcp:tool-execution-complete",()=>markActivity("tool-complete"));
  window.addEventListener("keydown",ev=>{
    if(ev.key!=="Enter"||ev.shiftKey||ev.altKey||ev.isComposing||ev.keyCode===229)return;
    const t=ev.target instanceof Element?ev.target:null;
    if(!t||t.closest(".monaco-editor"))return;
    if(t.closest('textarea, [role="textbox"][contenteditable], rich-textarea, ms-code-assistant-chat, ms-applet-generator-form'))markActivity("user-send");
  },!0);
  window.addEventListener("click",ev=>{
    const t=ev.target instanceof Element?ev.target:null;
    const btn=t&&t.closest(SEND_SEL);
    if(btn&&!btn.disabled&&btn.getAttribute("aria-disabled")!=="true"){
      const lbl=((btn.getAttribute("aria-label")||"")+" "+(btn.textContent||"")).trim();
      if(!STOP_RE.test(lbl))markActivity("user-send");
    }
  },!0);

  setInterval(()=>{tick();},5e3);
  window.__mcpWatchdog={
    version:"plan-b-v3",
    markActivity,
    resetSession,
    hasStructuredToolResult:_hasStructuredToolResult,
    tick,
    dismissAlert:removeBanner,
    getStatus:()=>({version:"plan-b-v3",hasSessionActivity,lastActivityAt,idleMs:Date.now()-lastActivityAt,lastEvent,rescuedCards,rescuedInserts,rescuedSubmits,rescuedFormatNudges,consecutiveFormatNudges,prunedPanels,idleNotified,busy:isPageBusy(),persistedCount:persistedKeys.size})
  };
  console.info("[MCP Watchdog] Plan B v3 active (B1=12s card rescue, B1.5=10s multi-result batch insert, B2=turn-gate sync, B3=15s stuck-submit, B4=5m idle alert, B5=12s malformed-JSONL auto-correction + O(N) & old-panel slimming)");
};`;

const FM_INIT_REPLACEMENT = `${WATCHDOG_HELPER}const Fm=()=>{if(typeof window>"u"||typeof document>"u"){Bt.debug("Function Call Renderer: Not running in a browser environment.");return}xR(),kM(),oM(),b2(),T2(),HO(),X.useCodeMirrorExtraction&&SR(),Hs(),X.function_result_selector&&X.function_result_selector.length>0&&Um(),dR(),ug(),X.function_result_selector&&X.function_result_selector.length>0&&yR(),gC(),__mcpInitWatchdog(),Bt.debug("Function call renderer initialized with improved parameter extraction and streaming support.")}`;

replaceExact('Patch 6c (Plan B-1/B-3/B-4 Global Autonomous Watchdog)', FM_INIT_TARGET, FM_INIT_REPLACEMENT);

// Patch 7a: ATP Native Injection Receiver + Patch 8a: Supervisor Command Receiver in content/index.iife.js
const SUPERVISOR_HELPER = `const __mcpSupervisorHandleCmd=async(action,payload)=>{
  const pl=payload&&typeof payload==="object"?payload:{};
  const getAdapter=async()=>{
    try{
      const ad=typeof Rn<"u"&&Rn&&Rn.getState?Rn.getState().getActiveAdapter():null;
      const p=ad&&(ad.plugin||ad.instance);
      if(p)return p;
    }catch{}
    try{
      if(typeof Ye<"u"&&Ye&&typeof Ye.getCurrentAdapterState==="function"){
        const st=await Ye.getCurrentAdapterState();
        if(st&&st.plugin)return st.plugin;
      }
    }catch{}
    return null;
  };
  const getChannelMode=()=>{
    try{
      if(typeof $e==="function"&&$e())return "gemini";
      if(typeof pr==="function"&&pr()){
        const p=typeof location<"u"?location.pathname:"";
        return /^\\/(?:app\\/)?apps\\/?$/i.test(p)?"aistudio_build_landing":"aistudio_build_app";
      }
      if(typeof Ir==="function"&&Ir())return "aistudio_prompts";
    }catch{}
    return "other";
  };
  const isVis=(el)=>{
    if(!el||!el.isConnected||el.hidden||el.closest("[hidden]"))return!1;
    try{
      const st=window.getComputedStyle(el);
      return st.display!=="none"&&st.visibility!=="hidden"&&st.visibility!=="collapse"&&st.opacity!=="0";
    }catch{return!0}
  };
  const findStopBtn=(adapter)=>{
    const isValidStop=(b)=>!!(b&&typeof b==="object"&&b.nodeType===1&&isVis(b)&&!b.closest('#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar, mat-dialog-container, [role="dialog"], .cdk-overlay-container, header, .chat-header, [class*="chat-header"], [class*="toolbar"]'));
    try{
      if(adapter&&typeof adapter.findVisibleStopControl==="function"){
        const ctx=typeof adapter.resolveComposerContext==="function"?adapter.resolveComposerContext():null;
        const b=adapter.findVisibleStopControl((ctx&&ctx.root)||document);
        if(isValidStop(b))return b;
      }
    }catch{}
    try{
      const STOP_RE=/\\bstop(?:\\s+(?:generating|response|answer|research))?\\b|\\bcancel\\s+(?:generating|response|answer|research)\\b|停止(?:生成|回答|研究)?|取消生成/i;
      const cands=document.querySelectorAll('button.stop-button, button.stop-generating, button[aria-label*="Stop" i], button[aria-label*="停止" i], button[aria-label*="Cancel generating" i], button[aria-label*="取消生成" i], [data-test-id*="stop"]');
      for(const b of cands){
        if(!isValidStop(b))continue;
        const lbl=((b.getAttribute("aria-label")||"")+" "+(b.textContent||"")).trim();
        if(STOP_RE.test(lbl)||b.classList.contains("stop-button")||b.classList.contains("stop-generating"))return b;
      }
    }catch{}
    return null;
  };
  const extractImmersivePanel=(mode)=>{
    if(mode!=="gemini")return {hasImmersivePanel:!1,immersiveTitle:"",immersiveText:"",isCode:!1};
    const isExt=(el)=>!!(el&&el.closest('#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, mat-dialog-container, [role="dialog"]'));
    const readCleanPanel=(el)=>{
      try{
        const body=el.querySelector('message-content, .markdown-main-panel, .markdown, [class*="markdown"], .ProseMirror, .cm-content, article')||el;
        const clone=body.cloneNode(!0);
        clone.querySelectorAll('.cdk-visually-hidden, .visually-hidden, .sr-only, [aria-hidden="true"], button, mat-icon, svg, script, style, nav, [class*="toolbar"], [class*="action-bar"], #mcp-button-wrapper, #mcp-popover-container').forEach(n=>n.remove());
        clone.querySelectorAll('h1,h2,h3,h4,h5,h6,p,li,tr,pre,blockquote,br,div').forEach(n=>{
          if(n.tagName==="BR")n.replaceWith(document.createTextNode("\\n"));
          else if(/^(?:H[1-6]|P|LI|TR|PRE|BLOCKQUOTE)$/.test(n.tagName)){
            n.appendChild(document.createTextNode("\\n"));
          }
        });
        return String(clone.textContent||"").replace(/\\r\\n/g,"\\n").replace(/[ \\t]+\\n/g,"\\n").replace(/\\n{3,}/g,"\\n\\n").trim();
      }catch{
        return String(el.innerText||el.textContent||"").trim();
      }
    };
    const sels=[
      'deep-research-immersive-panel',
      'immersive-panel',
      'extended-response-panel',
      'code-immersive-panel',
      '.immersive-editor',
      '.canvas-container',
      '[data-test-id*="immersive-panel"]',
      '[data-test-id*="deep-research-panel"]',
      '[data-test-id*="canvas"]',
      '[class*="immersive-panel"]',
      '[class*="deep-research-panel"]',
      '.cm-content'
    ];
    let bestEl=null,bestTxt="",bestIsCode=!1;
    for(const sel of sels){
      let list=[];
      try{list=Array.from(document.querySelectorAll(sel));}catch{}
      for(const el of list){
        if(!isVis(el)||isExt(el))continue;
        const txt=readCleanPanel(el);
        if(txt.length>bestTxt.length&&txt.length>=20){
          bestEl=el;bestTxt=txt;
          bestIsCode=sel==='code-immersive-panel'||sel==='.cm-content'||!!el.querySelector('.cm-content, code-editor');
        }
      }
    }
    if(!bestEl&&typeof window!=="undefined"&&window.innerWidth>0){
      try{
        const cands=Array.from(document.querySelectorAll('article, section, [role="complementary"], [class*="immersive"], [class*="panel"], [class*="report"], [class*="document"]'));
        for(const el of cands){
          if(!isVis(el)||isExt(el)||el.closest('chat-window, user-query, model-response, ms-code-assistant-chat'))continue;
          const r=typeof el.getBoundingClientRect==="function"?el.getBoundingClientRect():null;
          if(!r||r.width<240||r.height<240||r.left<window.innerWidth*0.30)continue;
          const txt=readCleanPanel(el);
          if(txt.length>=400&&txt.length>bestTxt.length){
            bestEl=el;bestTxt=txt;bestIsCode=!1;
          }
        }
      }catch{}
    }
    if(!bestEl||!bestTxt)return {hasImmersivePanel:!1,immersiveTitle:"",immersiveText:"",isCode:!1};
    let title="";
    try{
      const h=bestEl.querySelector('h1, h2, [class*="title"], header');
      if(h)title=String(h.textContent||"").replace(/\\s+/g," ").trim().slice(0,120);
    }catch{}
    if(!title)title=bestTxt.split("\\n")[0].slice(0,120);
    return {hasImmersivePanel:!0,immersiveTitle:title,immersiveText:bestTxt,isCode:bestIsCode};
  };
  const getChatRoot=()=>{
    try{
      return document.querySelector("ms-code-assistant-chat, ms-autoscroll-container, chat-window, main")||document;
    }catch{return document}
  };
  const getLastBoundary=(root)=>{
    const boundaries=Array.from(root.querySelectorAll('.function-result-container, [data-turn-role="user"], user-query, .user-prompt-container')).filter(el=>el.isConnected);
    const results=boundaries.filter(el=>el.classList.contains("function-result-container"));
    return {lastBoundary:boundaries.length?boundaries[boundaries.length-1]:null,resultCount:results.length};
  };
  const isAfter=(el,lb)=>{
    if(!lb)return!0;
    if(el===lb)return!1;
    return (lb.compareDocumentPosition(el)&Node.DOCUMENT_POSITION_FOLLOWING)!==0;
  };
  const cleanNodeText=(node,maxLen,mode)=>{
    try{
      const clone=node.cloneNode(!0);
      clone.querySelectorAll('.cdk-visually-hidden, .visually-hidden, .sr-only, [aria-hidden="true"], model-thoughts, .model-thoughts, .thought-container, .thoughts-container, .thinking-container, .response-footer, .follow-up-suggestions, .suggested-prompts, .suggestions-container, [data-test-id*="follow-up"], [data-test-id*="suggestion"], [class*="suggestion-"], [class*="follow-up"], [class*="next-step"], .function-block, .function-results-panel, .function-result-container, #mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, script, style, mat-icon, svg, button').forEach(n=>n.remove());
      let raw=String((clone.textContent||"").replace(/\\r\\n/g,"\\n").replace(/[ \\t]+\\n/g,"\\n").replace(/\\n{3,}/g,"\\n\\n")).trim();
      if(mode==="gemini"){
        raw=raw.replace(/^(?:Gemini\\s*(?:说|said)\\s*)+/i,"").replace(/(?:\\s*[^\\n。！？.!?]{0,24}(?:您可以继续|您还可以|接下来您可以)[：:]\\s*|\\s*[^\\n.!?]{0,30}You can continue[：:]\\s*)$/i,"").trim();
      }
      if(raw.length<=maxLen)return raw;
      return raw.slice(0,Math.floor(maxLen*0.35))+"\\n...[truncated "+(raw.length-maxLen)+" chars]...\\n"+raw.slice(-Math.floor(maxLen*0.6));
    }catch{return ""}
  };
  const collectTurns=(root,mode,maxTurns)=>{
    let rawNodes=[];
    try{
      if(mode==="gemini"){
        rawNodes=Array.from(root.querySelectorAll("user-query, model-response"));
      }else if(mode.startsWith("aistudio_build")){
        rawNodes=Array.from(root.querySelectorAll(".bubble"));
        if(rawNodes.length===0)rawNodes=Array.from(root.querySelectorAll("[data-turn-role]"));
        if(rawNodes.length===0)rawNodes=Array.from(root.querySelectorAll("ms-chat-turn, ms-turn"));
        if(rawNodes.length===0)rawNodes=Array.from(root.querySelectorAll('ms-prompt-chunk, .chat-turn-container, .turn-container, [class*="user-turn"], [class*="model-turn"]'));
      }else{
        rawNodes=Array.from(root.querySelectorAll("[data-turn-role]"));
        if(rawNodes.length===0)rawNodes=Array.from(root.querySelectorAll("ms-chat-turn, ms-turn"));
        if(rawNodes.length===0)rawNodes=Array.from(root.querySelectorAll('ms-prompt-chunk, .chat-turn-container, .turn-container, [class*="user-turn"], [class*="model-turn"]'));
      }
    }catch{}
    const nodes=[];
    for(const n of rawNodes){
      if(!n||!n.isConnected)continue;
      if(n.closest("#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar"))continue;
      if(rawNodes.some(p=>p!==n&&p.contains(n)))continue;
      nodes.push(n);
    }
    const turns=[];
    const slice=nodes.slice(-Math.max(1,maxTurns||3));
    for(let i=0;i<slice.length;i++){
      const n=slice[i];
      const tag=(n.tagName||"").toLowerCase();
      const roleAttr=(n.getAttribute("data-turn-role")||"").toLowerCase();
      const cls=String(n.className||"").toLowerCase();
      const isBubble=n.classList&&n.classList.contains("bubble");
      const isUser=isBubble
        ? n.classList.contains("user")
        : (tag==="user-query"||roleAttr==="user"||cls.includes("user-turn")||cls.includes("user-prompt")||n.classList.contains("function-result-container"));
      const role=isUser?"user":"assistant";
      const isLast=i===slice.length-1;
      const text=cleanNodeText(n,isLast&&role==="assistant"?12000:1800,mode);
      const blocks=Array.from(n.querySelectorAll(".function-block")).filter(b=>!b.closest(".function-results-panel")).map(b=>{
        const fn=(b.querySelector(".function-name, .function-block-title")?.textContent||"").trim().slice(0,80);
        const st=b.classList.contains("exec-running")?"running":b.classList.contains("exec-success")?"success":b.classList.contains("exec-error")?"error":"pending";
        return {name:fn||"tool",status:st};
      });
      turns.push({role,text,toolBlocks:blocks});
    }
    return {totalTurnNodes:nodes.length,recentTurns:turns,allTurnNodes:nodes};
  };
  const readServerTokenUsage=(mode,turnCount)=>{
    if(!mode||(!mode.startsWith("aistudio_build")&&mode!=="gemini")||turnCount<=0)return null;
    try{
      const raw=document.documentElement&&document.documentElement.dataset?document.documentElement.dataset.mcpTokenUsage:"";
      if(!raw)return null;
      const obj=JSON.parse(raw);
      if(!obj||typeof obj.promptTokens!=="number"||!Number.isFinite(obj.promptTokens)||obj.promptTokens<=0)return null;
      const m=String(location.pathname||"").match(/\\/(?:app\\/)?apps\\/([^/?#]+)/i);
      const curApp=m?m[1]:"";
      if(obj.appletId&&curApp&&obj.appletId!==curApp)return null;
      return {
        contextTokens:Math.round(obj.promptTokens),
        contextUncachedTokens:typeof obj.uncachedInputTokens==="number"?Math.round(obj.uncachedInputTokens):null,
        contextCachedTokens:typeof obj.cachedInputTokens==="number"?Math.round(obj.cachedInputTokens):null,
        contextOutputTokens:typeof obj.outputTokens==="number"?Math.round(obj.outputTokens):null,
        contextModel:String(obj.model||""),
        contextTokenSource:"aistudio_server_rpc",
        contextTokenRpc:String(obj.rpc||""),
        contextTokenTs:Number(obj.ts||0),
        contextRpcStale:!!obj.stale
      };
    }catch{return null;}
  };
  const readUiSelectedModel=(mode)=>{
    try{
      const ds=document.documentElement&&document.documentElement.dataset;
      if(!ds)return {uiSelectedModel:"",uiSelectedModelTs:0,liveDomModelLabel:"",modelDowngraded:!1};
      const m=String(location.pathname||"").match(/\\/(?:app\\/)?apps\\/([^/?#]+)/i);
      const curApp=m?m[1]:"";
      const sel=String(ds.mcpSelectedModel||"").trim();
      const selTs=Number(ds.mcpSelectedModelTs||0);
      const selApp=String(ds.mcpSelectedModelApp||"").trim();
      const selValid=!!(sel&&(!selApp||!curApp||selApp===curApp));
      let stm="";
      let stmTs=0;
      const rawStm=String(ds.mcpStreamModel||"").trim();
      if(rawStm){
        if(rawStm.startsWith("{")){
          try{
            const parsed=JSON.parse(rawStm);
            if(parsed&&parsed.model&&(!parsed.appletId||!curApp||parsed.appletId===curApp)){
              stm=String(parsed.model||"").trim();
              stmTs=Number(parsed.ts||0);
            }
          }catch{}
        }else{
          stm=rawStm;
          stmTs=Number(ds.mcpStreamModelTs||0);
        }
      }
      let liveDomModelLabel="";
      let modelDowngraded=!1;
      if(mode==="gemini"){
        try{
          const isExt=(el)=>!!(el&&el.closest&&el.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar"));
          const btn=Array.from(document.querySelectorAll("button, [role=button]")).filter(b=>isVis(b)&&!isExt(b)).find(b=>{
            const s=(((b.getAttribute&&b.getAttribute("aria-label"))||"")+" "+(b.textContent||"")).replace(/\\s+/g," ").trim().toLowerCase();
            return s.includes("打开模式选择器")||s.includes("模式选择器")||s.includes("model selector")||s.includes("mode picker")||s.includes("select model");
          })||null;
          if(btn){
            liveDomModelLabel=String(btn.textContent||"").replace(/\\s+/g," ").trim().slice(0,80);
            const low=liveDomModelLabel.toLowerCase();
            const isStrongDom=/(?:carbon|neon|pro|thinking|代码和复杂工作|更深入的分析)/i.test(low);
            if(isStrongDom)ds.mcpObservedStrongDomModel=liveDomModelLabel;
            const isAutoOrWeak=/(?:^|[^a-z])(?:auto|fast|flash|hydrogen|lite)(?:[^a-z]|$)|自动|日常帮助|快速|轻量/.test(low)&&!isStrongDom;
            const prevStrong=/(?:carbon|neon|pro|thinking|代码和复杂工作|更深入的分析)/i.test(sel||stm||String(ds.mcpObservedStrongDomModel||""));
            if(isAutoOrWeak&&prevStrong){
              modelDowngraded=!0;
            }
          }
        }catch{}
      }
      if(modelDowngraded){
        return {uiSelectedModel:"gemini-auto-downgraded",uiSelectedModelTs:Date.now(),liveDomModelLabel,modelDowngraded:!0};
      }
      if(stm&&(!selValid||stmTs>=selTs))return {uiSelectedModel:stm,uiSelectedModelTs:stmTs,liveDomModelLabel,modelDowngraded:!1};
      if(selValid)return {uiSelectedModel:sel,uiSelectedModelTs:selTs,liveDomModelLabel,modelDowngraded:!1};
      return {uiSelectedModel:"",uiSelectedModelTs:0,liveDomModelLabel,modelDowngraded:!1};
    }catch{return {uiSelectedModel:"",uiSelectedModelTs:0,liveDomModelLabel:"",modelDowngraded:!1};}
  };
  const collectContextStats=(nodes,includeText)=>{
    let totalChars=0;
    let hash=2166136261;
    const parts=[];
    const maxChars=1500000;
    for(const n of (nodes||[])){
      let t="";
      try{t=String(n.textContent||n.innerText||"");}catch{}
      if(!t)continue;
      totalChars+=t.length;
      const step=t.length>4000?Math.ceil(t.length/4000):1;
      for(let i=0;i<t.length;i+=step){
        hash^=t.charCodeAt(i);
        hash=Math.imul(hash,16777619)>>>0;
      }
      if(includeText&&parts.length<2000){
        const rem=maxChars-parts.reduce((a,b)=>a+b.length,0);
        if(rem>0)parts.push(t.length<=rem?t:t.slice(0,rem));
      }
    }
    hash^=totalChars;
    hash=Math.imul(hash,16777619)>>>0;
    const out={contextTextChars:totalChars,contextTextHash:totalChars>0?(totalChars.toString(16)+"-"+hash.toString(16)):""};
    if(includeText)out.contextText=parts.join("\\n\\n");
    return out;
  };
  const parseSentinel=(text)=>{
    const raw=String(text||"");
    if(!raw)return {sentinel:null,sentinelReason:""};
    // Strip Gemini UI trailing follow-up suggestion footer + fenced code blocks + single-line inline backticks
    let cleaned=raw.replace(/\\n\\s*(?:后续可用操作|Suggested\\s+follow-?ups?)[\\s\\S]{0,400}$/i,"");
    cleaned=cleaned.replace(/\`\`\`[\\s\\S]*?\`\`\`/g," ").replace(/\`[^\`\\n]+\`/g," ");
    const tail=cleaned.slice(-800);
    // Require standalone-line sentinels so inline prose mentioning the tag never false-triggers DONE/BLOCKED
    const bm=tail.match(/(?:^|\\r?\\n)\\s*\\[\\[SUPERVISOR_BLOCKED(?::\\s*([^\\]]+))?\\]\\]\\s*(?:\\r?\\n|$)/);
    if(bm)return {sentinel:"BLOCKED",sentinelReason:(bm[1]||"").trim()};
    if(/(?:^|\\r?\\n)\\s*\\[\\[SUPERVISOR_DONE\\]\\]\\s*(?:\\r?\\n|$)/.test(tail))return {sentinel:"DONE",sentinelReason:""};
    return {sentinel:null,sentinelReason:""};
  };
  const readDraft=(adapter)=>{
    try{
      if(typeof pr==="function"&&pr()&&typeof xa==="function"){
        const ae=xa();
        if(ae){
          const av=String("value" in ae?ae.value:(ae.innerText||ae.textContent||""));
          if(av)return av;
        }
      }
    }catch{}
    try{
      if(adapter&&typeof adapter.captureComposerSnapshot==="function"){
        const snap=adapter.captureComposerSnapshot();
        if(snap&&typeof snap.draft==="string"&&snap.draft)return snap.draft;
      }
    }catch{}
    try{
      const el=document.querySelector('ms-applet-generator-form ms-autocomplete-textarea [role="textbox"][contenteditable], ms-applet-generator-form [role="textbox"][contenteditable], ms-code-assistant-chat [role="textbox"][contenteditable], ms-code-assistant-chat textarea, ms-applet-generator-form textarea, rich-textarea [contenteditable="true"], [role="textbox"][contenteditable="true"], textarea');
      if(el)return String("value" in el?el.value:(el.innerText||el.textContent||""));
    }catch{}
    return "";
  };
  const parseGeminiUsagePage=(mode)=>{
    if(mode!=="gemini")return null;
    try{
      const pn=String(location.pathname||"").toLowerCase();
      if(!/^\\/(?:usage|settings)(?:\\/|$)/.test(pn))return null;
      const bodyTxt=String((document.body&&(document.body.innerText||document.body.textContent))||"").replace(/\\r\\n/g,"\\n");
      if(!bodyTxt||bodyTxt.length<12)return null;
      // v1.4.13: real /usage DOM has no "5 小时" label and puts a newline between "每周限额" and "已使用 35%" —
      // old regexes missed both and fell back to "first two % on the page" (wrong, e.g. 100/100).
      // New order: label -> first % within a window; then "已使用 X%" order; then any % (last resort).
      const norm=bodyTxt.replace(/\\u00a0/g," ");
      const pctFromSeg=(seg)=>{
        const m=seg.match(/(\\d{1,3})\\s*%/); if(!m)return null;
        const v=Number(m[1]); return Number.isFinite(v)&&v>=0&&v<=100?v:null;
      };
      const pctAfterLabel=(re,span)=>{
        const m=norm.match(re); if(!m)return null;
        return pctFromSeg(norm.slice(m.index,m.index+(span||260)));
      };
      const resetAfterLabel=(re,span)=>{
        const m=norm.match(re); if(!m)return "";
        const seg=norm.slice(m.index,m.index+(span||260));
        const r=seg.match(/(?:重置(?:时间)?\\s*[：:]|resets?\\s*(?:at|in|on)?\\s*[:：]?)\\s*([^\\n]{2,32})/i);
        return r?String(r[1]||"").trim():"";
      };
      const L5=/(?:当前用量|5\\s*(?:小时|h(?:our)?s?)|短期|short[- ]?term)/i;
      const LW=/(?:每\\s*周|周\\s*(?:上限|限额|用量)|weekly)/i;
      let fiveHourPct=pctAfterLabel(L5,260);
      let weeklyPct=pctAfterLabel(LW,260);
      if(fiveHourPct===null||weeklyPct===null){
        const usedPcts=Array.from(norm.matchAll(/已使用\\s*(\\d{1,3})\\s*%/g)).map(m=>Number(m[1])).filter(v=>Number.isFinite(v)&&v>=0&&v<=100);
        if(fiveHourPct===null&&usedPcts.length>=1)fiveHourPct=usedPcts[0];
        if(weeklyPct===null&&usedPcts.length>=2)weeklyPct=usedPcts[1];
      }
      if(fiveHourPct===null||weeklyPct===null){
        const allPcts=Array.from(norm.matchAll(/(\\d{1,3})\\s*%/g)).map(m=>Number(m[1])).filter(v=>Number.isFinite(v)&&v>=0&&v<=100);
        if(fiveHourPct===null&&allPcts.length>=1)fiveHourPct=allPcts[0];
        if(weeklyPct===null&&allPcts.length>=2)weeklyPct=allPcts[1];
      }
      if(fiveHourPct===null&&weeklyPct===null)return null;
      return {
        fiveHourPct,
        weeklyPct,
        fiveHourResetText:resetAfterLabel(L5,260),
        weeklyResetText:resetAfterLabel(LW,260),
        url:location.href,
        capturedAt:Date.now(),
        debugText:norm.replace(/\\s+/g," ").trim().slice(0,300),
      };
    }catch{return null;}
  };
  const inspectNow=async(opts)=>{
    const adapter=await getAdapter();
    const mode=getChannelMode();
    const root=getChatRoot();
    const {lastBoundary,resultCount}=getLastBoundary(root);
    const wd=window.__mcpWatchdog&&typeof window.__mcpWatchdog.getStatus==="function"?window.__mcpWatchdog.getStatus():null;
    const stopBtn=findStopBtn(adapter);
    const stopVisible=!!stopBtn;
    const runningExecCards=Array.from(root.querySelectorAll(".function-block.exec-running")).filter(b=>b.isConnected).length;
    const loadingPanels=Array.from(root.querySelectorAll(".function-results-loading")).filter(isVis).length;
    const pendingExecCards=Array.from(root.querySelectorAll(".function-block")).filter(b=>{
      if(!b.isConnected||!isAfter(b,lastBoundary))return!1;
      if(b.classList.contains("exec-running")||b.classList.contains("exec-success")||b.classList.contains("exec-error"))return!1;
      const btn=b.querySelector(".execute-button");
      return!!(btn&&!btn.disabled&&isVis(btn));
    }).length;
    const pendingInsertButtons=Array.from(root.querySelectorAll(".insert-result-button")).filter(b=>{
      return b.isConnected&&isAfter(b,lastBoundary)&&!b.disabled&&!b.classList.contains("insert-success")&&isVis(b);
    }).length;
    const draft=readDraft(adapter);
    const chipList=typeof ve<"u"&&ve&&Array.isArray(ve.chips)?ve.chips:[];
    const _isRealToolResultText=(txt)=>{
      if(typeof window<"u"&&window.__mcpWatchdog&&typeof window.__mcpWatchdog.hasStructuredToolResult==="function"){
        return window.__mcpWatchdog.hasStructuredToolResult(txt);
      }
      const s=String(txt||"");
      return /<function_result\\s+[^>]*call_id\\s*=/i.test(s);
    };
    const composerHasResult=_isRealToolResultText(draft)||chipList.some(c=>c&&(c.source==="tool-result"||(c.source!=="instructions"&&_isRealToolResultText(c.text))));
    const hasInstructionsChip=chipList.some(c=>c&&c.source==="instructions");
    const busy=!!(stopVisible||(wd&&wd.busy)||runningExecCards>0||loadingPanels>0||(window.__mcpExecPending||0)>0);
    let envVarRequired=!1;
    let envVarNames=[];
    if(mode.startsWith("aistudio_build")){
      try{
        const envInputs=Array.from(document.querySelectorAll('input[placeholder*="Secret value" i], input[placeholder*="secret" i], input[type="password"]')).filter(el=>isVis(el)&&!el.closest("#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar"));
        let envCard=null;
        for(const inp of envInputs){
          const card=inp.closest("form, section, mat-card, .env-var-prompt, div");
          if(card){
            const ct=String(card.textContent||"");
            if(/Enter\\s+your\\s+environment\\s+variable|输入(?:您的)?环境变量|Apply|应用/i.test(ct)){envCard=card;break;}
          }
        }
        if(!envCard){
          const cands=Array.from((root||document).querySelectorAll("div, section, form, mat-card")).filter(el=>isVis(el)&&!el.closest("#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar"));
          for(const el of cands){
            const ct=String(el.textContent||"");
            if(ct.length<=600&&/Enter\\s+your\\s+environment\\s+variable\\s+to\\s+continue|输入(?:您的)?环境变量以继续/i.test(ct)){envCard=el;break;}
          }
        }
        if(envCard){
          envVarRequired=!0;
          const rawParts=[String(envCard.textContent||"")];
          try{envCard.querySelectorAll("input, textarea").forEach(inp=>{if(inp.value)rawParts.push(String(inp.value));});}catch{}
          const matches=rawParts.join(" ").match(/\\b[A-Z][A-Z0-9_]{3,63}\\b/g)||[];
          const stopWords=new Set(["ENTER","VALUE","SECRET","APPLY","CLOSE","CANCEL","CONTINUE","VARIABLE","ENVIRONMENT","NAME"]);
          const preferUnder=matches.filter(w=>w.includes("_")&&!stopWords.has(w));
          const fallback=matches.filter(w=>!stopWords.has(w)&&w!=="MCP");
          envVarNames=Array.from(new Set(preferUnder.length?preferUnder:fallback)).slice(0,8);
        }
      }catch{}
    }
    let quotaExhausted=!1;
    let quotaMessage="";
    let regionBlocked=!1;
    let regionMessage="";
    let hasRetryButton=!1;
    try{
      const QUOTA_CARD_RE=/reached\\s+your\\s+daily|daily\\s+(?:google\\s+ai\\s+ultra\\s+)?limit|link\\s+(?:an?\\s+)?api\\s+key\\s+to\\s+continue|quota\\s+exceeded|rate\\s+limit\\s+exceeded|usage\\s+limit\\s+resets?|limit\\s+resets?\\s+at|每日限额|已达到.{0,24}(?:每日)?限额|关联\\s*API\\s*密钥即可继续|配额已用完|额度已用完|达到使用上限|用量限额重置时间/i;
      const REGION_BLOCK_RE=/您所在的地区目前不支持|所在地区(?:目前)?不支持|当前地区不可用|暂不支持您所在的地区|not\\s+(?:currently\\s+)?(?:supported|available)\\s+in\\s+your\\s+(?:region|country)|user\\s+location\\s+is\\s+not\\s+supported|available-regions/i;
      if(/\\/docs\\/available-regions(?:[/?#]|$)/i.test(String(location.pathname||""))){
        regionBlocked=!0;
        regionMessage="Redirected to /docs/available-regions";
      }
      const qScope=root||document;
      const qCands=Array.from(qScope.querySelectorAll('[class*="quota"], [class*="limit"], [class*="api-key"], [class*="upsell"], [class*="error"], [class*="banner"], [role="alert"], mat-card, section, div')).filter(el=>isVis(el)&&!el.closest("#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar, .function-block, .function-results-panel"));
      let regionEl=null;
      for(let i=qCands.length-1;i>=0;i--){
        const el=qCands[i];
        const ct=String(el.textContent||"").replace(/\\s+/g," ").trim();
        if(ct.length>=8&&ct.length<=420){
          if(!regionBlocked&&REGION_BLOCK_RE.test(ct)){
            if(!lastBoundary||isAfter(el,lastBoundary)||!!el.closest('[role="alert"], [class*="banner"], [class*="error"]')){
              regionBlocked=!0;
              regionEl=el;
              regionMessage=ct.slice(0,220);
            }
          }
          if(!quotaExhausted&&ct.length>=12&&QUOTA_CARD_RE.test(ct)){
            if(!lastBoundary||isAfter(el,lastBoundary)||!!el.closest('[role="alert"], [class*="banner"], [class*="quota"]')){
              quotaExhausted=!0;
              quotaMessage=ct.slice(0,220);
            }
          }
        }
        if(quotaExhausted&&regionBlocked)break;
      }
      const retryBtns=Array.from(qScope.querySelectorAll("button, [role=button]")).filter(b=>{
        if(!isVis(b)||b.disabled||b.closest("#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar, .function-block, .function-results-panel"))return!1;
        if(lastBoundary&&!isAfter(b,lastBoundary))return!1;
        const lbl=String((b.getAttribute&&b.getAttribute("aria-label"))||b.textContent||"").replace(/\\s+/g," ").trim();
        return /^(?:retry|try\\s+again|重试|再试一次)$/i.test(lbl);
      });
      hasRetryButton=retryBtns.length>0;
      // Ignore historical region-block cards from earlier turns once a newer turn exists after them
      if(regionBlocked&&regionEl&&!hasRetryButton&&!/\\/docs\\/available-regions(?:[/?#]|$)/i.test(String(location.pathname||""))){
        const allT=collectTurns(root,mode,2).allTurnNodes||[];
        const lastTN=allT.length?allT[allT.length-1]:null;
        if(lastTN&&lastTN!==regionEl&&!lastTN.contains(regionEl)&&isAfter(lastTN,regionEl)){
          regionBlocked=!1;
          regionMessage="";
        }
      }
    }catch{}
    let state="idle";
    if(runningExecCards>0||loadingPanels>0||(window.__mcpExecPending||0)>0)state="tool_running";
    else if(busy)state="generating";
    else if(regionBlocked)state="region_blocked";
    else if(quotaExhausted)state="quota_exhausted";
    else if(envVarRequired)state="env_var_required";
    else if(pendingInsertButtons>0||composerHasResult)state="waiting_insert";
    else if(pendingExecCards>0)state="plan_b_recovering";
    else if(wd&&wd.consecutiveFormatNudges>=2)state="circuit_breaker";
    else if(wd&&wd.idleNotified)state="stalled";
    let mcpStatus="unknown";
    try{if(typeof _n<"u"&&_n&&typeof _n.getState==="function")mcpStatus=_n.getState().status||"unknown";}catch{}
    let autoSettings=null;
    try{
      const st=typeof an<"u"&&an&&typeof an.getState==="function"?an.getState():null;
      const prefs=window.__mcpAutomationState||(st&&st.preferences)||null;
      autoSettings={mcpEnabled:st?st.mcpEnabled!==!1:!0,autoExecute:!!(prefs&&prefs.autoExecute),autoInsert:!!(prefs&&prefs.autoInsert),autoSubmit:!!(prefs&&prefs.autoSubmit)};
    }catch{}
    const maxTurns=opts&&opts.summaryOnly?2:Math.max(1,Math.min(12,Number(opts&&opts.recentTurns)||3));
    const {totalTurnNodes,recentTurns,allTurnNodes}=collectTurns(root,mode,maxTurns);
    const turnCount=Math.max(totalTurnNodes,resultCount);
    const serverTok=readServerTokenUsage(mode,turnCount);
    const uiModelInfo=readUiSelectedModel(mode);
    const ctxStats=collectContextStats(allTurnNodes,!!(opts&&opts.includeContextText));
    const CONTEXT_LIMIT_TOKENS=400000;
    const contextTokens=serverTok?serverTok.contextTokens:null;
    const contextHighRisk=typeof contextTokens==="number"&&contextTokens>=CONTEXT_LIMIT_TOKENS;
    const domNodes=document.getElementsByTagName("*").length;
    const oomRisk=(mode.startsWith("aistudio_build")&&(turnCount>=85||domNodes>=45000))?"high":(mode.startsWith("aistudio_build")&&(turnCount>=60||domNodes>=25000))?"medium":"low";
    const lastTurn=recentTurns.length?recentTurns[recentTurns.length-1]:null;
    const lastTurnRole=lastTurn?lastTurn.role:null;
    const lastAsst=[...recentTurns].reverse().find(t=>t.role==="assistant")||null;
    const lastAssistantReply=lastAsst?lastAsst.text:"";
    const {sentinel,sentinelReason}=parseSentinel(lastAssistantReply);
    const imm=extractImmersivePanel(mode);
    const geminiUsageQuota=parseGeminiUsagePage(mode);
    const effStopVisible=(mode==="gemini"&&turnCount===0&&!(wd&&wd.hasSessionActivity))?!1:stopVisible;
    const effBusy=!!(effStopVisible||(wd&&wd.busy&&!(mode==="gemini"&&turnCount===0&&!wd.hasSessionActivity))||runningExecCards>0||loadingPanels>0||(window.__mcpExecPending||0)>0);
    const effState=(mode==="gemini"&&turnCount===0&&!(wd&&wd.hasSessionActivity)&&state==="generating")?"idle":state;
    const out={
      ok:!0,
      site:mode==="gemini"?"Gemini":(mode.startsWith("aistudio")?"AI Studio":mode),
      adapterName:(adapter&&adapter.name)||mode,
      channelMode:mode,
      url:location.href,
      title:document.title,
      ts:Date.now(),
      state:effState,
      busy:effBusy,
      stopVisible:effStopVisible,
      mcpConnected:mcpStatus==="connected",
      mcpStatus,
      autoSettings,
      pendingExecCards,
      runningExecCards,
      pendingInsertButtons,
      composerHasResult,
      composerDraftLen:draft.trim().length,
      hasInstructionsChip,
      turnCount,
      toolResultCount:resultCount,
      domNodes,
      oomRisk,
      contextTokens,
      contextUncachedTokens:serverTok?serverTok.contextUncachedTokens:null,
      contextCachedTokens:serverTok?serverTok.contextCachedTokens:null,
      contextOutputTokens:serverTok?serverTok.contextOutputTokens:null,
      contextModel:serverTok?serverTok.contextModel:(uiModelInfo.uiSelectedModel||""),
      contextTokenSource:serverTok?serverTok.contextTokenSource:null,
      contextTokenRpc:serverTok?serverTok.contextTokenRpc:"",
      contextTokenTs:serverTok?serverTok.contextTokenTs:0,
      contextRpcStale:serverTok?!!serverTok.contextRpcStale:!1,
      uiSelectedModel:uiModelInfo.uiSelectedModel,
      uiSelectedModelTs:uiModelInfo.uiSelectedModelTs,
      liveDomModelLabel:uiModelInfo.liveDomModelLabel||"",
      modelDowngraded:!!uiModelInfo.modelDowngraded,
      regionBlocked,
      regionMessage,
      hasRetryButton,
      contextLimitTokens:CONTEXT_LIMIT_TOKENS,
      contextHighRisk,
      contextTextChars:ctxStats.contextTextChars,
      contextTextHash:ctxStats.contextTextHash,
      watchdog:wd,
      sentinel,
      sentinelReason,
      envVarRequired,
      envVarNames,
      quotaExhausted,
      quotaMessage,
      lastTurnRole,
      hasImmersivePanel:imm.hasImmersivePanel,
      immersiveTitle:imm.immersiveTitle,
      immersiveLen:imm.immersiveText.length,
      lastReplyLen:quotaExhausted?(quotaMessage.length+14):lastAssistantReply.length,
      lastReplyTail:quotaExhausted?(quotaMessage+" [daily limit]"):lastAssistantReply.slice(-300),
      fullReplyAvailable:!!(lastAssistantReply&&lastAssistantReply.length>0),
      geminiUsageQuota,
      network:(()=>{try{const r=document.documentElement&&document.documentElement.dataset&&document.documentElement.dataset.mcpNetSignal;if(!r)return null;const o=JSON.parse(r);return o&&typeof o==="object"?o:null;}catch{return null;}})()
    };
    if(!(opts&&opts.summaryOnly)||!!(opts&&opts.includeFullReply)){
      out.recentTurns=recentTurns;
      out.lastAssistantReply=lastAssistantReply;
      if(imm.hasImmersivePanel){
        out.immersiveReportText=imm.immersiveText.length<=48000?imm.immersiveText:(imm.immersiveText.slice(0,48000)+"\\n...[truncated "+(imm.immersiveText.length-48000)+" chars; use web_download_media for full file]...");
      }
    }
    if(opts&&opts.includeContextText){
      out.contextText=ctxStats.contextText||"";
    }
    return out;
  };
  if(action==="inspect"){
    return await inspectNow(pl);
  }
  if(action==="read_full_reply"){
    const snap=await inspectNow({recentTurns:1,includeFullReply:!0});
    const txt=String(snap.lastAssistantReply||"");
    return {ok:!0,source:"extension_dom_full",text:txt,length:txt.length,sentinel:snap.sentinel,network:snap.network||null};
  }
  if(action==="dispatch"){
    const adapter=await getAdapter();
    if(!adapter||typeof adapter.insertText!=="function")return {ok:!1,error:"no_active_adapter"};
    const prompt=String(pl.prompt||"").trim();
    if(!prompt)return {ok:!1,error:"empty_prompt"};
    const pre=await inspectNow({summaryOnly:!0});
    if(pre.composerDraftLen>0&&!pl.forceOverwriteDraft){
      return {ok:!1,error:"composer_has_user_draft",draftLen:pre.composerDraftLen,draftPreview:readDraft(adapter).trim().slice(0,120)};
    }
    const injMode=String(pl.injectInstructions||"auto").toLowerCase();
    const toolLossBlocked=!pre.hasInstructionsChip&&pre.sentinel==="BLOCKED"&&/(?:webcodex|web-supervisor|mcp|superassistant|tool|工具)[\\s\\S]{0,140}(?:compaction|stripped|not\\s+available|unavailable|missing|lost|re-?inject|未挂载|未提供|没有注入|缺失|丢失|剥离|不可用)/i.test(String(pre.sentinelReason||"")+" "+String(pre.lastReplyTail||""));
    const shouldInject=injMode==="always"||(injMode==="auto"&&((pre.turnCount===0&&!pre.hasInstructionsChip)||toolLossBlocked));
    let instructionsInjected=!1;
    if(shouldInject&&typeof yw==="function"){
      try{
        const insText=String(yw()||"").trim();
        if(insText){
          const lbl=typeof Ve==="function"?Ve("chips.mcpInstructions"):"MCP Instructions";
          const okIns=await adapter.insertText(insText,{source:"instructions",label:lbl,chipKey:"mcp-instructions"});
          instructionsInjected=okIns!==!1;
          await new Promise(r=>setTimeout(r,120));
        }
      }catch{}
    }
    let reqThink=String(pl.thinkingLevel||"auto").toLowerCase();
    if((!reqThink||reqThink==="auto")&&pre.channelMode==="aistudio_build_landing")reqThink="max";
    let thinkingLevelChanged=!1;
    let thinkingLevelWarning="";
    let thinkingLevelCurrent="";
    if(reqThink&&reqThink!=="auto"&&reqThink!=="none"){
      const isExtN=(el)=>!!(el&&el.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, .function-block"));
      const waitPick=async(fn,ms=1000)=>{
        const end=Date.now()+ms;
        while(Date.now()<end){const v=fn();if(v)return v;await new Promise(r=>setTimeout(r,80));}
        return fn();
      };
      const findOverlayOpt=(re)=>{
        const roots=Array.from(document.querySelectorAll('.gem-menu, .mat-mdc-menu-panel, .cdk-overlay-pane, [role="menu"], [role="listbox"]')).filter(el=>isVis(el)&&!isExtN(el));
        const pool=[];
        for(const r of roots){
          r.querySelectorAll('button, [role="menuitem"], [role="menuitemradio"], [role="option"], li, .gem-menu-item, .mat-mdc-option').forEach(el=>{
            if(isVis(el)&&!isExtN(el)&&!el.disabled&&el.getAttribute("aria-disabled")!=="true")pool.push(el);
          });
        }
        const hits=[];
        for(const it of pool){
          const t=((it.getAttribute("aria-label")||"")+" "+(it.textContent||"")).replace(/\\s+/g," ").trim();
          if(t&&t.length<=260&&re.test(t))hits.push({el:it,len:t.length});
        }
        if(hits.length===0)return null;
        const leaves=hits.filter(m=>!hits.some(o=>o.el!==m.el&&m.el.contains(o.el)));
        return (leaves.length?leaves:hits).sort((a,b)=>a.len-b.len)[0].el;
      };
      const cleanBtnLabel=(b)=>{
        try{
          const c=b.cloneNode(!0);
          c.querySelectorAll("mat-icon, svg, .material-symbols-outlined, .material-icons, .google-symbols").forEach(n=>n.remove());
          return String(c.textContent||"").replace(/\\s+/g," ").trim();
        }catch{return String(b.textContent||"").replace(/\\s+/g," ").trim();}
      };
      if(pre.channelMode.startsWith("aistudio_build")){
        const BUILD_LEVELS={default:{idx:0,re:/默认|Default|标准/i},plan:{idx:1,re:/\\bPlan\\b|规划|计划/i},max:{idx:2,re:/\\bMax\\b|Maximum|最高|最大|极限/i}};
        const spec=BUILD_LEVELS[reqThink];
        if(spec){
          const allBtns=Array.from(document.querySelectorAll("button")).filter(b=>isVis(b)&&!isExtN(b)&&!b.disabled);
          const lvlBtn=document.querySelector("button.mode-selector-button, button.mode-trigger")||allBtns.find(b=>{
            const t=cleanBtnLabel(b);
            const a=String(b.getAttribute("aria-label")||"").trim();
            return /^(?:默认|Default|Plan|PLAN|规划|计划|Max|MAX|Maximum|标准|最高|最大|极限)(?:\\s*(?:mode|模式))?$/i.test(t)||/generation\\s*mode|生成模式|thinking|思考/i.test(a);
          });
          if(lvlBtn){
            const cur=cleanBtnLabel(lvlBtn)||String(lvlBtn.getAttribute("aria-label")||"").trim();
            thinkingLevelCurrent=cur;
            if(spec.re.test(cur)){
              thinkingLevelChanged=!1;
            }else{
              lvlBtn.click();
              const findModePopup=()=>{
                const cands=Array.from(document.querySelectorAll('.cdk-overlay-pane, [role="dialog"], [role="menu"], .mat-mdc-menu-panel')).filter(el=>isVis(el)&&!isExtN(el));
                return cands.find(el=>el.querySelector('button.mode-stop, input[type="range"], [role="slider"], .mode-callout')||/Default\\s*mode|Plan\\s*mode|Max\\s*mode|Generation\\s*mode|默认模式|计划模式|规划模式|最大模式|生成模式/i.test(el.textContent||""))||null;
              };
              const closePopup=(pop)=>{
                try{document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:!0}));}catch{}
                try{
                  const bd=document.querySelector(".cdk-overlay-backdrop");
                  if(bd&&isVis(bd))bd.click();
                  else if(pop&&isVis(pop)&&lvlBtn&&isVis(lvlBtn))lvlBtn.click();
                }catch{}
              };
              const popup=await waitPick(findModePopup,1000);
              if(popup){
                const callout=popup.querySelector(".mode-callout");
                const calloutTxt=String((callout&&callout.textContent)||popup.textContent||"");
                const modeStops=Array.from(popup.querySelectorAll("button.mode-stop")).filter(isVis);
                const maxStopDisabled=modeStops.length>=3&&(modeStops[2].disabled||modeStops[2].getAttribute("aria-disabled")==="true");
                if(reqThink==="max"&&(maxStopDisabled||!!callout||/Max\\s*mode\\s*is\\s*only\\s*available\\s*in\\s*new\\s*apps|Remix\\s*this\\s*app|仅(?:适用于|在)新应用|复制应用以启用/i.test(calloutTxt))){
                  thinkingLevelWarning="max_mode_requires_new_app_or_remix";
                  closePopup(popup);
                }else{
                  let switched=!1;
                  const directBtn=Array.from(popup.querySelectorAll("button.mode-stop, button")).filter(el=>isVis(el)&&!el.disabled&&el.getAttribute("aria-disabled")!=="true").find(el=>{const t=cleanBtnLabel(el);return t.length<=24&&spec.re.test(t);})
                    ||(modeStops.length===3&&modeStops[spec.idx]&&!modeStops[spec.idx].disabled&&modeStops[spec.idx].getAttribute("aria-disabled")!=="true"?modeStops[spec.idx]:null);
                  if(directBtn){
                    directBtn.click();
                    switched=!0;
                  }
                  if(!switched){
                    const slider=popup.querySelector('input[type="range"]');
                    if(slider&&!slider.disabled){
                      const minV=Number(slider.min||0),maxV=Number(slider.max||2);
                      const targetV=Math.max(minV,Math.min(maxV,spec.idx));
                      const setter=typeof HTMLInputElement<"u"&&HTMLInputElement.prototype?Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")?.set:null;
                      if(setter)setter.call(slider,String(targetV));else slider.value=String(targetV);
                      slider.dispatchEvent(new Event("input",{bubbles:!0}));
                      slider.dispatchEvent(new Event("change",{bubbles:!0}));
                      switched=!0;
                    }
                  }
                  if(!switched){
                    const opt=findOverlayOpt(spec.re)||Array.from(popup.querySelectorAll("span, div, label")).filter(el=>isVis(el)&&!el.disabled).find(el=>{const t=cleanBtnLabel(el);return t.length<=24&&spec.re.test(t);});
                    if(opt){opt.click();switched=!0;}
                  }
                  if(switched){
                    await new Promise(r=>setTimeout(r,200));
                    thinkingLevelChanged=!0;
                    thinkingLevelCurrent=cleanBtnLabel(lvlBtn)||reqThink;
                    closePopup(popup);
                  }else{
                    thinkingLevelWarning="build_thinking_option_not_found:"+reqThink;
                    closePopup(popup);
                  }
                }
              }else{
                thinkingLevelWarning="build_generation_mode_popup_not_found";
                try{document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:!0}));}catch{}
              }
            }
          }else{
            thinkingLevelWarning="build_thinking_button_not_found";
          }
        }
      }else if(pre.channelMode==="gemini"){
        const GEM_MODES={deep_think:/Deep\\s*Think|深度思考/i,thinking:/Thinking|思考/i,pro:/\\bPro\\b/i,flash:/Flash|Fast|快速/i,fast:/Fast|Flash|快速/i,neon:/Neon/i,default:/Neon|Pro|Fast|Flash/i};
        const pat=GEM_MODES[reqThink];
        if(pat){
          const modeBtn=Array.from(document.querySelectorAll('button, [role="button"]')).filter(b=>isVis(b)&&!isExtN(b)&&!b.disabled).find(b=>{
            const a=String(b.getAttribute("aria-label")||"").trim();
            const tid=String(b.getAttribute("data-test-id")||"").toLowerCase();
            return /打开模式选择器|模式选择器|model\\s*selector|mode\\s*picker|Select\\s*model/i.test(a)||tid.includes("mode-menu")||tid.includes("model-selector");
          });
          if(modeBtn){
            const cur=((modeBtn.getAttribute("aria-label")||"")+" "+(modeBtn.textContent||"")).replace(/\\s+/g," ").trim();
            thinkingLevelCurrent=cur;
            if(pat.test(cur)){
              thinkingLevelChanged=!1;
            }else{
              modeBtn.click();
              const opt=await waitPick(()=>findOverlayOpt(pat),1100);
              if(opt){
                opt.click();
                thinkingLevelChanged=!0;
                thinkingLevelCurrent=String(opt.textContent||opt.getAttribute("aria-label")||"").replace(/\\s+/g," ").trim();
                await new Promise(r=>setTimeout(r,220));
              }else{
                thinkingLevelWarning="gemini_mode_option_not_found:"+reqThink;
                try{document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:!0}));}catch{}
              }
            }
          }else{
            thinkingLevelWarning="gemini_mode_button_not_found";
          }
        }
      }
    }
    const reqTool=String(pl.geminiTool||"none").toLowerCase();
    let geminiToolSelected=!1;
    let geminiToolWarning="";
    if(reqTool&&reqTool!=="none"&&typeof $e==="function"&&$e()){
      const TOOL_PATTERNS={
        search:/在\\s*Google\\s*上搜索|Google\\s*Search|Search\\s*with\\s*Google/i,
        image:/制作图片|Create\\s*image|Generate\\s*image|Imagen/i,
        canvas:/\\bCanvas\\b/i,
        deep_research:/Deep\\s*Research|深度研究/i,
        video:/制作视频|Create\\s*video|Generate\\s*video/i,
        music:/制作音乐|Create\\s*music|Generate\\s*music/i
      };
      const pat=TOOL_PATTERNS[reqTool];
      if(pat){
        const isExtNode=(el)=>!!(el&&el.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, .function-block"));
        const waitMenu=async(fn,ms=1800)=>{
          const end=Date.now()+ms;
          while(Date.now()<end){
            const v=fn();
            if(v)return v;
            await new Promise(r=>setTimeout(r,80));
          }
          return fn();
        };
        const getMenuRoots=()=>{
          const roots=Array.from(document.querySelectorAll('.gem-menu, .submenu-gem-menu, [role="menu"], .mat-mdc-menu-panel, .cdk-overlay-pane')).filter(el=>isVis(el)&&!isExtNode(el));
          return roots;
        };
        const findMenuItem=(re)=>{
          const roots=getMenuRoots();
          const pool=[];
          const seen=new Set();
          const addNode=(el)=>{if(el&&!seen.has(el)&&isVis(el)&&!isExtNode(el)&&!el.disabled&&el.getAttribute("aria-disabled")!=="true"){seen.add(el);pool.push(el);}};
          for(const r of roots){
            r.querySelectorAll('button, [role="menuitem"], [role="menuitemcheckbox"], [role="menuitemradio"], [role="option"], [role="button"], a, li, .gem-menu-item').forEach(addNode);
          }
          if(pool.length===0){
            document.querySelectorAll('[role="menuitem"], [role="menuitemcheckbox"], [role="menuitemradio"], button.mat-mdc-menu-item, .gem-menu button, .submenu-gem-menu button').forEach(addNode);
          }
          const matches=[];
          for(const it of pool){
            const txt=((it.getAttribute("aria-label")||"")+" "+(it.textContent||"")).replace(/\\s+/g," ").trim();
            if(txt&&txt.length<=120&&re.test(txt))matches.push({el:it,len:txt.length});
          }
          if(matches.length>0){
            const leafMatches=matches.filter(m=>!matches.some(o=>o.el!==m.el&&m.el.contains(o.el)));
            const list=leafMatches.length>0?leafMatches:matches;
            list.sort((a,b)=>a.len-b.len);
            return list[0].el;
          }
          const leafFallback=[];
          for(const r of roots){
            if(!r.matches||(!r.matches('.gem-menu, .submenu-gem-menu, [role="menu"]')&&!String(r.id||"").startsWith("ng-menu-")))continue;
            const els=Array.from(r.querySelectorAll("div, span, p")).filter(el=>isVis(el)&&!isExtNode(el));
            for(const el of els){
              const txt=String(el.textContent||"").replace(/\\s+/g," ").trim();
              if(txt&&txt.length<=64&&re.test(txt))leafFallback.push({el,len:txt.length});
            }
          }
          if(leafFallback.length>0){
            const deepest=leafFallback.filter(m=>!leafFallback.some(o=>o.el!==m.el&&m.el.contains(o.el)));
            const pick=(deepest.length>0?deepest:leafFallback).sort((a,b)=>a.len-b.len)[0].el;
            return pick.closest('button, [role="menuitem"], [role="menuitemcheckbox"], [role="menuitemradio"], [role="button"], li, [tabindex], .gem-menu-item')||pick;
          }
          return null;
        };
        const findPlusBtn=()=>{
          const ctx=typeof adapter.resolveComposerContext==="function"?adapter.resolveComposerContext():null;
          const inputEl=(ctx&&ctx.input)||document.querySelector('rich-textarea, [contenteditable="true"][role="textbox"], .ql-editor');
          const composerScope=(ctx&&(ctx.root||ctx.container))||(inputEl&&typeof inputEl.closest==="function"&&inputEl.closest("input-container, .input-area-container, .input-area, form, fieldset, .bottom-container"))||null;
          const isPlus=(b)=>{
            const aria=String(b.getAttribute("aria-label")||"").trim();
            const tip=String(b.getAttribute("mattooltip")||"").trim();
            const rawTxt=String(b.textContent||"").replace(/\\s+/g," ").trim();
            const lbl=(aria+" "+tip+" "+rawTxt).trim();
            if(/主菜单|Main\\s*menu|关闭菜单|收起|侧边栏|navigation/i.test(aria+" "+tip))return!1;
            const iconEl=b.querySelector("mat-icon, .material-symbols-outlined, .material-icons, .google-symbols");
            const icon=String((iconEl&&(iconEl.getAttribute("fonticon")||iconEl.textContent))||"").trim().toLowerCase();
            return icon==="add"||icon==="add_circle"||icon==="add_2"||rawTxt==="+"||/上传和工具|Upload\\s*and\\s*tools|打开上传文件菜单|添加文件|添加内容|上传文件|Open\\s*upload|Add\\s*files|Upload\\s*file|Plus\\s*menu|菜单选项|工具菜单|Tools\\s*menu/i.test(lbl);
          };
          const scan=(sc)=>Array.from(sc.querySelectorAll("button")).filter(b=>isVis(b)&&!isExtNode(b)&&!b.disabled&&isPlus(b));
          const leadWrap=document.querySelector(".leading-actions-wrapper");
          if(leadWrap){
            const inLead=scan(leadWrap);
            if(inLead.length>0)return inLead[0];
            const firstLeadBtn=Array.from(leadWrap.querySelectorAll("button")).find(b=>isVis(b)&&!isExtNode(b)&&!b.disabled);
            if(firstLeadBtn)return firstLeadBtn;
          }
          if(composerScope){
            const inScope=scan(composerScope);
            if(inScope.length>0)return inScope[0];
          }
          const all=scan(document);
          if(all.length===0)return null;
          if(all.length===1)return all[0];
          if(inputEl&&typeof inputEl.getBoundingClientRect==="function"){
            const ir=inputEl.getBoundingClientRect();
            const scored=all.map(b=>{const br=typeof b.getBoundingClientRect==="function"?b.getBoundingClientRect():{top:0};return {b,d:Math.abs(br.top-ir.top)};}).sort((a,b)=>a.d-b.d);
            return scored[0].b;
          }
          return all[all.length-1];
        };
        const alreadyOpen=!!findMenuItem(/更多工具|More\\s*tools|制作图片|在\\s*Google\\s*上搜索|Canvas|Deep\\s*Research/i);
        const plusBtn=alreadyOpen?null:findPlusBtn();
        if(alreadyOpen||plusBtn){
          if(plusBtn)plusBtn.click();
          let targetItem=await waitMenu(()=>findMenuItem(pat),900);
          if(!targetItem){
            const moreItem=findMenuItem(/更多工具|More\\s*tools/i);
            if(moreItem){
              try{if(typeof PointerEvent==="function")moreItem.dispatchEvent(new PointerEvent("pointerenter",{bubbles:!0}));}catch{}
              try{moreItem.dispatchEvent(new MouseEvent("mouseenter",{bubbles:!0}));}catch{}
              try{moreItem.dispatchEvent(new MouseEvent("mouseover",{bubbles:!0}));}catch{}
              targetItem=await waitMenu(()=>findMenuItem(pat),320);
              if(!targetItem){
                moreItem.click();
                targetItem=await waitMenu(()=>findMenuItem(pat),1200);
              }
            }
          }
          if(targetItem){
            targetItem.click();
            geminiToolSelected=!0;
            await new Promise(r=>setTimeout(r,220));
          }else{
            const pLbl=plusBtn?String(plusBtn.getAttribute("aria-label")||plusBtn.textContent||"").replace(/\\s+/g," ").trim().slice(0,40):"already_open";
            const mRoots=getMenuRoots();
            const sample=[];
            for(const r of mRoots){
              Array.from(r.querySelectorAll('button, [role="menuitem"], li, .gem-menu-item')).slice(0,8).forEach(el=>{
                const t=String(el.getAttribute("aria-label")||el.textContent||"").replace(/\\s+/g," ").trim().slice(0,32);
                if(t&&sample.length<6)sample.push(t);
              });
            }
            geminiToolWarning="gemini_tool_menu_item_not_found:"+reqTool+"|plus="+pLbl+"|menus="+mRoots.length+"|items="+sample.join(",");
            try{document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:!0}));}catch{}
          }
        }else{
          geminiToolWarning="gemini_plus_button_not_found";
        }
      }
    }
    let inserted=!1;
    const prevFlushing=typeof ve<"u"&&ve?ve.flushing:void 0;
    if(typeof ve<"u"&&ve)ve.flushing=!0;
    try{inserted=await adapter.insertText(prompt)!==!1;}finally{if(typeof ve<"u"&&ve)ve.flushing=prevFlushing;}
    if(!inserted)return {ok:!1,error:"insert_text_failed",channelMode:pre.channelMode};
    let attachedCount=0;
    const rawAttachments=Array.isArray(pl.files)&&pl.files.length>0?pl.files:(Array.isArray(pl.images)?pl.images:[]);
    if(rawAttachments.length>0){
      const files=[];
      for(const im of rawAttachments){
        if(!im||!im.dataBase64)continue;
        try{
          const bin=atob(String(im.dataBase64).replace(/\\s+/g,""));
          const bytes=new Uint8Array(bin.length);
          for(let k=0;k<bin.length;k++)bytes[k]=bin.charCodeAt(k);
          files.push(new File([bytes],im.fileName||"supervisor_attachment.bin",{type:im.mimeType||"application/octet-stream",lastModified:Date.now()}));
        }catch{}
      }
      if(files.length>0){
        if(typeof adapter.attachMediaFiles==="function"){
          if(await adapter.attachMediaFiles(files))attachedCount=files.length;
        }else if(typeof adapter.attachFile==="function"){
          for(const f of files){if(await adapter.attachFile(f))attachedCount++;}
        }
      }
      if(attachedCount===0){
        return {ok:!1,error:"attachment_inject_failed",requestedAttachments:rawAttachments.length,channelMode:pre.channelMode};
      }
    }
    let submitted=!1;
    let landingSubmitFailed=!1;
    if(pl.autoSubmit!==!1&&typeof adapter.submitForm==="function"){
      await new Promise(r=>setTimeout(r,200));
      try{if(typeof Qn==="function"&&Qn()&&typeof od==="function")od();}catch{}
      try{submitted=await adapter.submitForm({submissionKind:"user",canProceed:()=>!0})!==!1;}catch{}
      if(submitted&&pre.channelMode==="aistudio_build_landing"){
        let confirmed=!1;
        for(let step=0;step<10;step++){
          await new Promise(r=>setTimeout(r,250));
          const curMode=getChannelMode();
          const curDraft=readDraft(adapter).trim();
          const curStop=!!findStopBtn(adapter);
          if(curMode!=="aistudio_build_landing"||curDraft.length===0||curStop){
            confirmed=!0;
            break;
          }
        }
        if(!confirmed){
          submitted=!1;
          landingSubmitFailed=!0;
        }
      }
      if(submitted&&window.__mcpWatchdog&&typeof window.__mcpWatchdog.markActivity==="function"){
        window.__mcpWatchdog.markActivity("supervisor-dispatch");
      }
    }
    if(landingSubmitFailed){
      return {
        ok:!1,
        error:"landing_submit_rejected_or_rate_limited",
        hint:"Clicked Send on /apps landing page but page stayed on /apps with draft intact (often CreateApplet 429 rate limit). Reuse the project's existing /apps/<id> app and click in-app '+' (action='new_session') instead of creating a new app.",
        inserted,
        submitted:!1,
        draftStillPresent:!0,
        instructionsInjected,
        attachedCount,
        geminiToolSelected,
        geminiToolWarning,
        thinkingLevelChanged,
        thinkingLevelCurrent,
        thinkingLevelWarning,
        channelMode:pre.channelMode,
        beforeTurnCount:pre.turnCount,
        beforeResultCount:pre.toolResultCount,
        beforeReplyLen:pre.lastReplyLen
      };
    }
    return {
      ok:pl.autoSubmit===!1?inserted:submitted,
      inserted,
      submitted,
      instructionsInjected,
      attachedCount,
      geminiToolSelected,
      geminiToolWarning,
      thinkingLevelChanged,
      thinkingLevelCurrent,
      thinkingLevelWarning,
      channelMode:pre.channelMode,
      beforeTurnCount:pre.turnCount,
      beforeResultCount:pre.toolResultCount,
      beforeReplyLen:pre.lastReplyLen
    };
  }
  if(action==="intervene"){
    const sub=String(pl.interveneAction||pl.action||"").toLowerCase();
    const adapter=await getAdapter();
    if(sub==="select_model"){
      const wanted=String(pl.model||"").toLowerCase();
      if(wanted!=="neon"&&wanted!=="carbon"&&wanted!=="hydrogen"){
        return {ok:!1,error:"invalid_model",model:wanted};
      }
      const site=getChannelMode();
      const sleep=(ms)=>new Promise(r=>setTimeout(r,ms));
      const norm=(s)=>String(s||"").replace(/\\s+/g," ").trim();
      const waitFor=async(fn,ms,step)=>{
        const end=Date.now()+ms;
        let v=null;
        while(Date.now()<end){
          try{v=fn();}catch{}
          if(v)return v;
          await sleep(step||120);
        }
        try{v=fn();}catch{}
        return v||null;
      };
      const isExtUi=(el)=>!!(el&&el.closest&&el.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar"));
      const isActionable=(el)=>!!(el&&isVis(el)&&!el.disabled&&!isExtUi(el));
      const labelOf=(el)=>{
        if(!el)return "";
        let t=String((el.getAttribute&&el.getAttribute("aria-label"))||"");
        try{
          const ids=String((el.getAttribute&&el.getAttribute("aria-labelledby"))||"");
          if(ids&&typeof document.getElementById==="function"){
            t+=" "+ids.split(/\\s+/).map(id=>{const n=document.getElementById(id);return n&&n.textContent?n.textContent:"";}).join(" ");
          }
        }catch{}
        t+=" "+String(el.textContent||"");
        return norm(t);
      };
      const isModelText=(text)=>{
        const s=String(text||"").toLowerCase();
        if(site==="gemini"){
          if(wanted==="carbon")return /(?:^|[^a-z])carbon(?:[^a-z]|$)|4\s*carbon|geminicarbon|(?:^|[^a-z])pro(?:[^a-z]|$)|代码和复杂工作/i.test(s);
          if(wanted==="neon")return /(?:^|[^a-z])neon(?:[^a-z]|$)|4\s*neon|geminineon|(?:^|[^a-z])thinking(?:[^a-z]|$)|更深入的分析/i.test(s);
          if(wanted==="hydrogen")return /(?:^|[^a-z])hydrogen(?:[^a-z]|$)|4\s*hydrogen|geminihydrogen|(?:^|[^a-z])(?:flash|fast)(?:[^a-z]|$)|日常帮助/i.test(s);
        }
        if(!s.includes(wanted))return false;
        return s.includes("gemini")||s.includes(" 4 ")||s.includes("4 "+wanted)||s.includes("4"+wanted);
      };
      const clickEl=(el)=>{try{el.click();return true;}catch{return false;}};
      const firePointerClick=(el)=>{
        if(!el)return false;
        try{if(typeof el.focus==="function")el.focus();}catch{}
        try{if(typeof PointerEvent==="function")el.dispatchEvent(new PointerEvent("pointerdown",{bubbles:!0,cancelable:!0,composed:!0,button:0}));}catch{}
        try{if(typeof MouseEvent==="function"){el.dispatchEvent(new MouseEvent("mousedown",{bubbles:!0,cancelable:!0,composed:!0,button:0}));el.dispatchEvent(new MouseEvent("mouseup",{bubbles:!0,cancelable:!0,composed:!0,button:0}));}}catch{}
        return clickEl(el);
      };
      if(site==="gemini"){
        const MODE_HINT_RE=/(?:carbon|neon|hydrogen|自动|auto|pro|thinking|flash|fast|代码和复杂工作|更深入的分析|日常帮助)/i;
        const modeBtn=()=>Array.from(document.querySelectorAll("button, [role=button], .input-area-switch")).filter(isActionable).find(b=>{
          const s=labelOf(b).toLowerCase();
          return s.includes("打开模式选择器")||s.includes("模式选择器")||s.includes("model selector")||s.includes("mode picker")||s.includes("select model");
        })||null;
        const menuRoot=()=>{
          const byNgId=Array.from(document.querySelectorAll('div, ng-menu, [role="menu"]')).filter(isVis).find(m=>{
            if(isExtUi(m))return false;
            const mid=String((m.getAttribute&&m.getAttribute("id"))||m.id||"");
            return /^ng-menu-/i.test(mid)&&MODE_HINT_RE.test(labelOf(m));
          });
          if(byNgId)return byNgId;
          return Array.from(document.querySelectorAll('[id^="ng-menu-"], ng-menu, [role="menu"], [role="listbox"], [role="radiogroup"], .gem-menu, .mat-mdc-menu-panel, .cdk-overlay-pane')).filter(isVis).find(m=>{
          if(isExtUi(m))return false;
          const mid=String((m.getAttribute&&m.getAttribute("id"))||m.id||"");
          if(/^ng-menu-/i.test(mid)&&MODE_HINT_RE.test(labelOf(m)))return true;
          if(m.querySelector('[role="radio"], [role="menuitemradio"], [role="option"], input[type="radio"]'))return true;
          const items=Array.from(m.querySelectorAll('[role="menuitem"], .gem-menu-item, .ng-star-inserted, button, li')).filter(isVis);
          return items.some(it=>{const t=labelOf(it);return t.length>0&&t.length<=120&&MODE_HINT_RE.test(t);});
          })||null;
        };
        const optionIn=(root)=>{
          if(!root)return null;
          const explicit=Array.from(root.querySelectorAll('[role="radio"], [role="menuitemradio"], [role="option"], [role="menuitem"], mat-radio-button, [aria-checked], .gem-menu-item, .mat-mdc-menu-item, button')).filter(e=>isVis(e)&&!isExtUi(e));
          const hit1=explicit.find(e=>{const t=labelOf(e);return t.length<=140&&isModelText(t);});
          if(hit1)return hit1;
          const radioInp=Array.from(root.querySelectorAll('input[type="radio"]')).find(inp=>isModelText(labelOf(inp.parentElement||inp)));
          if(radioInp)return radioInp.parentElement||radioInp;
          if(root!==document){
            const directKids=Array.from(root.children||[]).filter(e=>isVis(e)&&!isExtUi(e));
            const hit2=directKids.find(e=>{const t=labelOf(e);return t.length>0&&t.length<=140&&isModelText(t);});
            if(hit2)return hit2;
            const starKids=Array.from(root.querySelectorAll('.ng-star-inserted, li, [tabindex]')).filter(e=>isVis(e)&&!isExtUi(e));
            const hit3=starKids.find(e=>{const t=labelOf(e);return t.length>0&&t.length<=120&&isModelText(t);});
            if(hit3)return hit3;
          }
          return null;
        };
        const btn=modeBtn();
        if(!btn)return {ok:!1,error:"mode_selector_not_found",channelMode:"gemini"};
        const before=labelOf(btn);
        let root=menuRoot();
        try{
          if(!root){
            clickEl(btn);
            root=await waitFor(()=>menuRoot(),900,100);
          }
          if(!root){
            firePointerClick(btn);
            root=await waitFor(()=>menuRoot(),1200,100);
          }
          if(!root){
            try{if(typeof btn.focus==="function")btn.focus();btn.dispatchEvent(new KeyboardEvent("keydown",{key:"ArrowDown",code:"ArrowDown",bubbles:!0,cancelable:!0}));}catch{}
            root=await waitFor(()=>menuRoot(),2500,120);
          }
          const opt=optionIn(root||document);
          if(!opt){
            const seenOpts=root?Array.from(root.children||[]).map(c=>labelOf(c)).filter(Boolean).slice(0,8):[];
            return {ok:!1,error:"model_option_not_found",model:wanted,before,menuOpened:!!root,availableOptions:seenOpts,channelMode:"gemini"};
          }
          clickEl(opt);
          await sleep(180);
          const quickBtn=modeBtn();
          if(!quickBtn||!isModelText(labelOf(quickBtn))){firePointerClick(opt);}
          await sleep(350);
          const afterBtn=await waitFor(()=>{const b=modeBtn();return b&&isModelText(labelOf(b))?b:null;},2500,150)||modeBtn();
          const after=labelOf(afterBtn);
          if(isModelText(after)){
            try{if(document.documentElement&&document.documentElement.dataset){document.documentElement.dataset.mcpSelectedModel="models/gemini-4-"+wanted;document.documentElement.dataset.mcpSelectedModelTs=String(Date.now());document.documentElement.dataset.mcpSelectedModelApp="";}}catch{}
          }
          return {ok:isModelText(after),model:wanted,before,after,channelMode:"gemini"};
        }finally{
          if(menuRoot()){
            try{document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:true}));}catch{}
            await sleep(120);
          }
        }
      }
      if(site==="aistudio_build_app"||site==="aistudio_build_landing"){
        const panel=()=>Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"], .mat-mdc-dialog-container, .cdk-overlay-pane, [id^="mat-mdc-dialog"], aside')).filter(isVis).find(d=>{
          const s=String(d.textContent||"").toLowerCase();
          if((s.includes("select")&&s.includes("model")&&s.includes("chat"))||s.includes("custom instructions")||s.includes("自定义指令")||s.includes("integrations"))return true;
          return !!d.querySelector("#mat-select-1");
        })||null;
        const findChatTab=(p)=>{
          if(!p)return null;
          return Array.from(p.querySelectorAll('button, [role="tab"], a, li')).filter(isActionable).find(el=>{
            const t=labelOf(el);
            return /^(?:chat|对话|聊天)$/i.test(t);
          })||null;
        };
        const selectIn=(p)=>{
          if(p){
            const sels=Array.from(p.querySelectorAll('mat-select, [role="combobox"]')).filter(isVis);
            const hit=sels.find(x=>{const s=labelOf(x).toLowerCase();return s.includes("select")&&s.includes("model")&&s.includes("chat");});
            if(hit)return hit;
            const byId=p.querySelector("#mat-select-1");
            if(byId&&isVis(byId))return byId;
          }
          const globalHit=Array.from(document.querySelectorAll('mat-select, [role="combobox"]')).filter(isVis).find(x=>{const s=labelOf(x).toLowerCase();return s.includes("select")&&s.includes("model")&&s.includes("chat");});
          if(globalHit)return globalHit;
          const byId=document.querySelector("#mat-select-1");
          if(byId&&isVis(byId))return byId;
          return null;
        };
        const findSettingsBtn=()=>Array.from(document.querySelectorAll("button, [role=button]")).filter(isActionable).find(b=>{
          const s=labelOf(b).toLowerCase();
          return s==="设置"||s==="settings"||s.indexOf("设置 ")==0||s.indexOf("settings ")==0;
        })||null;
        const readSelect=(el)=>{
          if(!el)return "";
          const v=el.querySelector(".mat-mdc-select-value-text, .mat-mdc-select-value");
          return norm((v&&v.textContent)||el.textContent||"");
        };
        const closeSettings=(selEl)=>{
          let closed=!1;
          try{
            let panelEl=panel();
            if(!panelEl&&selEl&&selEl.closest)panelEl=selEl.closest('mat-dialog-container, [role="dialog"], .mat-mdc-dialog-container, .cdk-overlay-pane, [id^="mat-mdc-dialog"], aside');
            if(panelEl){
              const closeBtn=Array.from(panelEl.querySelectorAll("button")).filter(b=>isVis(b)&&/关闭|close/i.test(labelOf(b)))[0]||null;
              if(closeBtn){clickEl(closeBtn);closed=true;}
            }
            if(!closed){try{document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:true}));closed=true;}catch{}}
          }catch{}
          return closed;
        };
        let p=panel();
        let sel=selectIn(p);
        let openedByUs=!1;
        if(!sel){
          const sb=findSettingsBtn();
          if(!sb)return {ok:!1,error:"build_settings_button_not_found",channelMode:site};
          clickEl(sb);
          openedByUs=!0;
          await waitFor(()=>panel()||selectIn(null),4000,120);
          p=panel();
          sel=selectIn(p);
          if(!sel&&p){
            const chatTab=findChatTab(p);
            if(chatTab){
              clickEl(chatTab);
              sel=await waitFor(()=>selectIn(panel()),4000,120);
            }
          }
          if(!sel)sel=await waitFor(()=>selectIn(panel()),3000,120);
        }
        let closed=!1;
        try{
          if(!sel)return {ok:!1,error:"build_model_selector_not_found",channelMode:site};
          const before=readSelect(sel);
          const trigger=sel.querySelector(".mat-mdc-select-trigger")||sel;
          clickEl(trigger);
          let opt=await waitFor(()=>Array.from(document.querySelectorAll('mat-option, .mat-mdc-option, [role="option"]')).filter(isVis).find(o=>isModelText(labelOf(o)))||null,2500,100);
          if(!opt){
            clickEl(sel);
            opt=await waitFor(()=>Array.from(document.querySelectorAll('mat-option, .mat-mdc-option, [role="option"]')).filter(isVis).find(o=>isModelText(labelOf(o)))||null,4000,120);
          }
          if(!opt)return {ok:!1,error:"model_option_not_found",model:wanted,before,channelMode:site};
          clickEl(opt);
          await sleep(400);
          const after=await waitFor(()=>{const v=readSelect(sel);return isModelText(v)?v:null;},2000,150)||readSelect(sel);
          if(isModelText(after)){
            try{
              if(document.documentElement&&document.documentElement.dataset){
                const m=String(location.pathname||"").match(/\\/(?:app\\/)?apps\\/([^/?#]+)/i);
                document.documentElement.dataset.mcpSelectedModel="models/gemini-4-"+wanted;
                document.documentElement.dataset.mcpSelectedModelTs=String(Date.now());
                document.documentElement.dataset.mcpSelectedModelApp=m?m[1]:"";
              }
            }catch{}
          }
          closed=closeSettings(sel);
          await sleep(250);
          return {ok:isModelText(after),model:wanted,before,after,channelMode:site,settingsClosed:closed};
        }finally{
          if((openedByUs||panel())&&!closed){
            closeSettings(sel);
            await sleep(150);
          }
        }
      }
      return {ok:!1,error:"select_model_unsupported_page",channelMode:site};
    }
    if(sub==="stop"){
      const clickCancelConfirm=()=>{
        const dlgs=Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]')).filter(isVis);
        for(const dlg of dlgs){
          const btns=Array.from(dlg.querySelectorAll("button")).filter(b=>isVis(b)&&!b.disabled);
          for(const b of btns){
            const t=String((b.getAttribute("aria-label")||"")+" "+(b.textContent||"")).trim();
            if(/是[，,]?\\s*取消|Yes[,.]?\\s*cancel|Confirm\\s*cancel|Cancel\\s*response/i.test(t)){
              b.click();
              return !0;
            }
          }
        }
        return !1;
      };
      if(clickCancelConfirm())return {ok:!0,stopped:!0,confirmedDialog:!0};
      const btn=findStopBtn(adapter);
      if(!btn)return {ok:!0,stopped:!1,reason:"no_visible_stop_button"};
      btn.click();
      await new Promise(r=>setTimeout(r,300));
      const confirmedDialog=clickCancelConfirm();
      return {ok:!0,stopped:!0,confirmedDialog};
    }
    if(sub==="dismiss_alert"){
      if(window.__mcpWatchdog&&typeof window.__mcpWatchdog.dismissAlert==="function")window.__mcpWatchdog.dismissAlert();
      return {ok:!0,dismissed:!0};
    }
    if(sub==="new_chat"){
      const isExtN=(el)=>!!(el&&el.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, .function-block"));
      const isComposerN=(el)=>!!(el&&el.closest(".input-container, .prompt-box-container, ms-applet-generator-form, footer"));
      const NEW_CHAT_RE=/^(?:新对话|新建对话|开始新对话|开启新对话|New\\s*chat|Start\\s*(?:a\\s*)?new\\s*chat|New\\s*conversation)$/i;
      const getBtnLabel=(b)=>String((b.getAttribute("aria-label")||"")+" "+(b.getAttribute("mattooltip")||"")+" "+(b.getAttribute("title")||"")).replace(/\\s+/g," ").trim();
      const getBtnText=(b)=>String(b.textContent||"").replace(/\\s+/g," ").trim();
      const scanScope=(sc)=>Array.from(sc.querySelectorAll("button")).filter(b=>isVis(b)&&!b.disabled&&b.getAttribute("aria-disabled")!=="true"&&!isExtN(b)&&!isComposerN(b));
      const chatHost=document.querySelector("ms-code-assistant-chat")||document;
      const cands=scanScope(chatHost);
      let plusBtn=cands.find(b=>{
        const lbl=getBtnLabel(b);
        const txt=getBtnText(b);
        return NEW_CHAT_RE.test(lbl)||NEW_CHAT_RE.test(txt)||/新对话|New\\s*chat/i.test(lbl);
      })||null;
      if(!plusBtn&&chatHost!==document){
        plusBtn=scanScope(document).find(b=>{
          const lbl=getBtnLabel(b);
          return NEW_CHAT_RE.test(lbl)||/新对话|New\\s*chat/i.test(lbl);
        })||null;
      }
      if(!plusBtn){
        return {ok:!1,error:"in_app_new_chat_button_not_found",channelMode:getChannelMode(),url:location.href};
      }
      const turnCountBefore=collectTurns(getChatRoot(),getChannelMode(),1).totalTurnNodes;
      const btnLabel=getBtnLabel(plusBtn)||getBtnText(plusBtn)||"+";
      plusBtn.click();
      let clickedMenuItem=!1;
      await new Promise(r=>setTimeout(r,300));
      const menus=Array.from(document.querySelectorAll('.mat-mdc-menu-panel, .cdk-overlay-pane [role="menu"], [role="menu"]')).filter(el=>isVis(el)&&!isExtN(el));
      for(const m of menus){
        const items=Array.from(m.querySelectorAll('button, [role="menuitem"], a, li')).filter(el=>isVis(el)&&!el.disabled&&el.getAttribute("aria-disabled")!=="true"&&!isExtN(el));
        const hit=items.find(el=>{
          const t=String((el.getAttribute("aria-label")||"")+" "+(el.textContent||"")).replace(/\\s+/g," ").trim();
          return NEW_CHAT_RE.test(t)||/新对话|新建对话|New\\s*chat/i.test(t);
        });
        if(hit){
          hit.click();
          clickedMenuItem=!0;
          await new Promise(r=>setTimeout(r,300));
          break;
        }
      }
      let turnCountAfter=collectTurns(getChatRoot(),getChannelMode(),1).totalTurnNodes;
      for(let i=0;i<8&&turnCountAfter>0;i++){
        await new Promise(r=>setTimeout(r,250));
        turnCountAfter=collectTurns(getChatRoot(),getChannelMode(),1).totalTurnNodes;
      }
      if(turnCountBefore>0&&turnCountAfter>=turnCountBefore){
        return {
          ok:!1,
          error:"in_app_new_chat_did_not_reset",
          label:btnLabel,
          clickedMenuItem,
          turnCountBefore,
          turnCountAfter,
          channelMode:getChannelMode(),
          url:location.href
        };
      }
      if(window.__mcpWatchdog){
        try{if(typeof window.__mcpWatchdog.dismissAlert==="function")window.__mcpWatchdog.dismissAlert();}catch{}
        try{
          if(typeof window.__mcpWatchdog.resetSession==="function")window.__mcpWatchdog.resetSession("new-chat");
          else if(typeof window.__mcpWatchdog.markActivity==="function")window.__mcpWatchdog.markActivity("new-chat");
        }catch{}
      }
      try{if(document.documentElement)document.documentElement.removeAttribute("data-mcp-token-usage");}catch{}
      try{window.dispatchEvent(new CustomEvent("mcp-token-tap-reset"));}catch{}
      try{if(typeof ve<"u"&&ve){if(typeof ve.clear==="function")ve.clear();else if(Array.isArray(ve.chips))ve.chips.length=0;}}catch{}
      return {
        ok:!0,
        mode:"in_app_new_chat",
        label:btnLabel,
        clickedMenuItem,
        turnCountBefore,
        turnCountAfter,
        channelMode:getChannelMode(),
        url:location.href
      };
    }
    if(sub==="start_research"){
      const btns=Array.from(document.querySelectorAll("button")).filter(b=>isVis(b)&&!b.disabled&&!b.closest("#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar"));
      for(const b of btns){
        const lbl=((b.getAttribute("aria-label")||"")+" "+(b.textContent||"")).trim();
        if(/^(?:开始研究|Start\\s*research|开始深度研究)$/i.test(lbl)){
          b.click();
          if(window.__mcpWatchdog&&typeof window.__mcpWatchdog.markActivity==="function")window.__mcpWatchdog.markActivity("start-research");
          return {ok:!0,started:!0,label:lbl};
        }
      }
      return {ok:!1,error:"start_research_button_not_found"};
    }
    if(sub==="rescue"){
      const root=getChatRoot();
      const {lastBoundary}=getLastBoundary(root);
      const execBtns=Array.from(root.querySelectorAll(".function-block")).filter(b=>{
        if(!b.isConnected||!isAfter(b,lastBoundary))return!1;
        if(b.classList.contains("exec-running")||b.classList.contains("exec-success")||b.classList.contains("exec-error"))return!1;
        const btn=b.querySelector(".execute-button");
        return!!(btn&&!btn.disabled&&isVis(btn));
      }).map(b=>b.querySelector(".execute-button")).filter(Boolean);
      if(execBtns.length>0){
        for(const btn of execBtns){
          btn.setAttribute("data-mcp-watchdog-exec","1");
          btn.click();
          await new Promise(r=>setTimeout(r,220));
        }
        return {ok:!0,rescueAction:"clicked_execute_buttons",count:execBtns.length};
      }
      const draft=readDraft(adapter);
      const chipList=typeof ve<"u"&&ve&&Array.isArray(ve.chips)?ve.chips:[];
      const _hasResFn=(window.__mcpWatchdog&&typeof window.__mcpWatchdog.hasStructuredToolResult==="function")?window.__mcpWatchdog.hasStructuredToolResult:(s)=>String(s||"").includes("<function_result");
      const hasRes=_hasResFn(draft)||chipList.some(c=>c&&(c.source==="tool-result"||_hasResFn(c.text)));
      if(hasRes&&adapter&&typeof adapter.submitForm==="function"){
        try{if(typeof Qn==="function"&&Qn()&&typeof od==="function")od();}catch{}
        const subOk=await adapter.submitForm({submissionKind:"auto",canProceed:()=>!0})!==!1;
        return {ok:subOk,rescueAction:"submitted_stuck_composer",submitted:subOk};
      }
      const insBtns=Array.from(root.querySelectorAll(".insert-result-button")).filter(b=>b.isConnected&&isAfter(b,lastBoundary)&&!b.disabled&&!b.classList.contains("insert-success")&&isVis(b));
      if(insBtns.length>0){
        for(const ib of insBtns){
          ib.setAttribute("data-mcp-wd-batch-insert","1");
          ib.click();
          await new Promise(r=>setTimeout(r,260));
        }
        let subOk=!1;
        if(adapter&&typeof adapter.submitForm==="function"){
          await new Promise(r=>setTimeout(r,280));
          try{if(typeof Qn==="function"&&Qn()&&typeof od==="function")od();}catch{}
          try{subOk=await adapter.submitForm({submissionKind:"auto",canProceed:()=>!0})!==!1;}catch{}
        }
        return {ok:!0,rescueAction:"batch_inserted_results",count:insBtns.length,submitted:subOk};
      }
      const retryBtns=Array.from(root.querySelectorAll("button, [role=button]")).filter(b=>{
        if(!b.isConnected||!isVis(b)||b.disabled||b.closest("#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar, .function-block, .function-results-panel"))return!1;
        if(lastBoundary&&!isAfter(b,lastBoundary))return!1;
        const lbl=String((b.getAttribute&&b.getAttribute("aria-label"))||b.textContent||"").replace(/\\s+/g," ").trim();
        return /^(?:retry|try\\s+again|重试|再试一次)$/i.test(lbl);
      });
      if(retryBtns.length>0){
        const rb=retryBtns[retryBtns.length-1];
        rb.click();
        return {ok:!0,rescueAction:"clicked_retry_button",count:1};
      }
      if(window.__mcpWatchdog&&typeof window.__mcpWatchdog.tick==="function"){
        await window.__mcpWatchdog.tick();
        return {ok:!0,rescueAction:"watchdog_tick"};
      }
      return {ok:!0,rescueAction:"noop"};
    }
    if(sub==="retry_error"){
      const root=getChatRoot();
      const {lastBoundary}=getLastBoundary(root);
      const retryBtns=Array.from(root.querySelectorAll("button, [role=button]")).filter(b=>{
        if(!b.isConnected||!isVis(b)||b.disabled||b.closest("#mcp-button-wrapper, #mcp-popover-container, .mcp-sidebar, .function-block, .function-results-panel"))return!1;
        if(lastBoundary&&!isAfter(b,lastBoundary))return!1;
        const lbl=String((b.getAttribute&&b.getAttribute("aria-label"))||b.textContent||"").replace(/\\s+/g," ").trim();
        return /^(?:retry|try\\s+again|重试|再试一次)$/i.test(lbl);
      });
      if(retryBtns.length>0){
        retryBtns[retryBtns.length-1].click();
        return {ok:!0,action:"retry_error",clicked:!0};
      }
      return {ok:!1,action:"retry_error",error:"retry_button_not_found"};
    }
    return {ok:!1,error:"unknown_intervene_action:"+sub};
  }
  if(action==="custom_instructions"){
    if(!(typeof pr==="function"&&pr())){
      return {ok:!1,error:"only_supported_on_aistudio_build",channelMode:getChannelMode()};
    }
    const mode=String(pl.mode||"get").toLowerCase();
    const waitFor=async(fn,ms=3000)=>{
      const end=Date.now()+ms;
      while(Date.now()<end){
        const v=fn();
        if(v)return v;
        await new Promise(r=>setTimeout(r,100));
      }
      return fn();
    };
    const isExtEl=(el)=>!!(el&&el.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar, .function-block"));
    const findDrawerTextarea=()=>{
      const exact=document.querySelector('#custom-si-textarea, textarea.custom-system-instructions-textarea');
      if(exact&&isVis(exact)&&!isExtEl(exact)){
        const panel=exact.closest('mat-dialog-container, [role="dialog"], .cdk-overlay-pane')||exact.parentElement||document;
        return {ta:exact,panel};
      }
      const dialogs=Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]')).filter(d=>isVis(d)&&!isExtEl(d));
      for(const dlg of dialogs){
        const ta=dlg.querySelector("textarea");
        if(ta&&isVis(ta)&&!ta.closest("ms-applet-generator-form, ms-code-assistant-chat")){
          return {ta,panel:dlg};
        }
      }
      return null;
    };
    const findCloseBtn=(scope)=>{
      const root=scope||document;
      const exact=root.querySelector('button[aria-label="关闭面板"], button[aria-label="Close panel"], button[aria-label="Close"]');
      if(exact&&isVis(exact)&&!isExtEl(exact)&&!exact.disabled)return exact;
      const btns=Array.from(root.querySelectorAll("button")).filter(b=>isVis(b)&&!isExtEl(b)&&!b.disabled);
      for(const b of btns){
        const lbl=((b.getAttribute("aria-label")||"")+" "+(b.textContent||"")).trim();
        const icon=(b.querySelector("mat-icon, .material-symbols-outlined, .material-icons")?.textContent||"").trim().toLowerCase();
        if(/^(?:取消|Cancel)$/i.test(lbl))return b;
        if(icon==="close"||/^(?:close|关闭|关闭面板|×|✕)$/i.test(lbl))return b;
      }
      return null;
    };
    const closePanel=async()=>{
      for(let step=0;step<3;step++){
        const dialogs=Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]')).filter(d=>isVis(d)&&!isExtEl(d));
        const topDlg=dialogs.length?dialogs[dialogs.length-1]:null;
        if(!topDlg)break;
        const cb=findCloseBtn(topDlg);
        if(!cb)break;
        cb.click();
        await new Promise(r=>setTimeout(r,240));
      }
    };
    const findCustomInstrRow=()=>{
      const exact=document.querySelector('button[aria-label="View or modify system instructions"], button[aria-label*="system instructions" i]');
      if(exact&&isVis(exact)&&!isExtEl(exact))return exact;
      const dialogs=Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]')).filter(d=>isVis(d)&&!isExtEl(d));
      for(const dlg of dialogs){
        const cands=Array.from(dlg.querySelectorAll('button, [role="button"], .card-container')).filter(el=>isVis(el)&&!isExtEl(el));
        for(const el of cands){
          const t=((el.getAttribute("aria-label")||"")+" "+(el.textContent||"")).trim();
          if(/Custom instructions|View or modify system instructions|自定义指令/i.test(t))return el;
        }
      }
      return null;
    };
    const findHeaderSettingsGear=()=>{
      const exactBtns=Array.from(document.querySelectorAll('button[aria-label="设置"], button[aria-label="Settings"]')).filter(b=>isVis(b)&&!isExtEl(b)&&!b.disabled&&!b.closest('mat-dialog-container, [role="dialog"], [class*="usage"], [class*="subscription"], ms-applet-generator-form, ms-code-assistant-chat'));
      if(exactBtns.length>0)return exactBtns[0];
      const btns=Array.from(document.querySelectorAll("button")).filter(b=>isVis(b)&&!isExtEl(b)&&!b.disabled);
      const hits=[];
      for(const b of btns){
        if(b.closest('mat-dialog-container, [role="dialog"], [class*="usage"], [class*="subscription"], ms-applet-generator-form, ms-code-assistant-chat'))continue;
        const lbl=((b.getAttribute("aria-label")||"")+" "+(b.getAttribute("mattooltip")||"")+" "+(b.textContent||"")).trim();
        const icon=(b.querySelector("mat-icon, .material-symbols-outlined, .material-icons")?.textContent||"").trim().toLowerCase();
        if(icon==="settings"||/\\bsettings\\b|设置/i.test(lbl)){
          const rect=typeof b.getBoundingClientRect==="function"?b.getBoundingClientRect():{top:0};
          hits.push({b,top:rect.top});
        }
      }
      hits.sort((a,b)=>a.top-b.top);
      return hits.length?hits[0].b:null;
    };
    const findChatSettingsTab=()=>{
      const dialogs=Array.from(document.querySelectorAll('mat-dialog-container, [role="dialog"]')).filter(d=>isVis(d)&&!isExtEl(d));
      for(const dlg of dialogs){
        const tabs=Array.from(dlg.querySelectorAll('button, [role="tab"]')).filter(b=>isVis(b)&&!isExtEl(b)&&!b.disabled);
        for(const b of tabs){
          const t=String((b.getAttribute("aria-label")||"")+" "+(b.textContent||"")).replace(/\\s+/g," ").trim();
          if(/^(?:[•·●]\\s*)?(?:Chat|聊天|对话)$/i.test(t)||/\\bChat\\b/i.test(String(b.textContent||"").trim())&&String(b.textContent||"").trim().length<=16)return b;
        }
      }
      return null;
    };
    let found=findDrawerTextarea();
    if(!found){
      let row=findCustomInstrRow();
      if(!row){
        const gear=findHeaderSettingsGear();
        if(!gear){
          if(getChannelMode()==="aistudio_build_landing")return {ok:!1,error:"custom_instructions_requires_app_page",hint:"Global Custom instructions dialog is only available inside an /apps/<id> page, not on the /apps landing page. Send the first prompt (or open any /apps/<id> tab) and call web_build_instructions again."};
          return {ok:!1,error:"settings_gear_not_found"};
        }
        gear.click();
        row=await waitFor(findCustomInstrRow,1200);
        if(!row){
          const chatTab=await waitFor(findChatSettingsTab,1200);
          if(chatTab){
            chatTab.click();
            row=await waitFor(findCustomInstrRow,2200);
          }
        }
      }
      if(!row){
        await closePanel();
        if(getChannelMode()==="aistudio_build_landing")return {ok:!1,error:"custom_instructions_requires_app_page",hint:"Global Custom instructions dialog is only available inside an /apps/<id> page, not on the /apps landing page."};
        return {ok:!1,error:"custom_instructions_row_not_found"};
      }
      row.click();
      found=await waitFor(findDrawerTextarea,3000);
    }
    if(!found)return {ok:!1,error:"custom_instructions_textarea_not_found"};
    const {ta,panel}=found;
    const prevVal=String(ta.value||"");
    if(mode==="get"){
      await closePanel();
      return {ok:!0,mode:"get",instructions:prevVal,length:prevVal.length};
    }
    const findActionBtn=(re)=>{
      const scopes=[panel,document].filter(Boolean);
      for(const sc of scopes){
        const btns=Array.from(sc.querySelectorAll("button")).filter(b=>isVis(b)&&!isExtEl(b));
        for(const b of btns){
          const lbl=((b.getAttribute("aria-label")||"")+" "+(b.textContent||"")).trim();
          if(re.test(lbl))return b;
        }
      }
      return null;
    };
    const isEnabledBtn=(b)=>!!(b&&!b.disabled&&b.getAttribute("aria-disabled")!=="true"&&!b.classList.contains("mat-mdc-button-disabled"));
    if(mode==="reset"){
      const resetBtn=findActionBtn(/^(?:重置|Reset)$/i);
      if(resetBtn&&isEnabledBtn(resetBtn)){
        resetBtn.click();
        await new Promise(r=>setTimeout(r,250));
      }else{
        const setter=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,"value")?.set;
        try{ta.focus();}catch{}
        if(setter)setter.call(ta,"");else ta.value="";
        ta.dispatchEvent(new Event("input",{bubbles:!0,composed:!0}));
        ta.dispatchEvent(new Event("change",{bubbles:!0,composed:!0}));
      }
      const saveBtn=await waitFor(()=>{const b=findActionBtn(/Save changes|保存更改|保存/i);return isEnabledBtn(b)?b:null;},1800);
      let saved=!1;
      if(saveBtn){saveBtn.click();saved=!0;await new Promise(r=>setTimeout(r,500));}
      await closePanel();
      return {ok:!0,mode:"reset",saved,previousLength:prevVal.length,newLength:0};
    }
    if(mode==="set"){
      const nextVal=String(pl.instructions??"");
      if(nextVal===prevVal){
        await closePanel();
        return {ok:!0,mode:"set",unchanged:!0,saved:!1,length:nextVal.length};
      }
      const setter=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,"value")?.set;
      try{ta.focus();}catch{}
      ta.dispatchEvent(new Event("focus",{bubbles:!0}));
      if(setter)setter.call(ta,nextVal);else ta.value=nextVal;
      try{ta.dispatchEvent(new InputEvent("input",{bubbles:!0,composed:!0,inputType:"insertText",data:nextVal}));}catch{ta.dispatchEvent(new Event("input",{bubbles:!0,composed:!0}));}
      ta.dispatchEvent(new Event("change",{bubbles:!0,composed:!0}));
      try{ta.dispatchEvent(new KeyboardEvent("keyup",{bubbles:!0,key:" "}));}catch{}
      let saveBtn=await waitFor(()=>{const b=findActionBtn(/Save changes|保存更改|保存/i);return isEnabledBtn(b)?b:null;},1200);
      if(!saveBtn){
        try{
          ta.focus();
          if(typeof ta.select==="function")ta.select();
          document.execCommand&&document.execCommand("insertText",!1,nextVal);
          ta.dispatchEvent(new Event("input",{bubbles:!0,composed:!0}));
          ta.dispatchEvent(new Event("change",{bubbles:!0,composed:!0}));
          ta.dispatchEvent(new Event("blur",{bubbles:!0}));
        }catch{}
        saveBtn=await waitFor(()=>{const b=findActionBtn(/Save changes|保存更改|保存/i);return isEnabledBtn(b)?b:null;},1800);
      }
      if(!saveBtn){
        const diagBtns=Array.from((panel||document).querySelectorAll("button")).filter(b=>isVis(b)&&!isExtEl(b)).map(b=>({txt:String(b.textContent||"").trim().slice(0,30),aria:b.getAttribute("aria-label")||"",dis:!!b.disabled,ariaDis:b.getAttribute("aria-disabled")||""})).slice(0,10);
        await closePanel();
        return {ok:!1,error:"save_changes_button_disabled_or_not_found",taId:ta.id||"",taClass:String(ta.className||"").slice(0,80),previousLength:prevVal.length,attemptedLength:nextVal.length,diagBtns};
      }
      saveBtn.click();
      await new Promise(r=>setTimeout(r,600));
      await closePanel();
      return {ok:!0,mode:"set",saved:!0,previousLength:prevVal.length,newLength:nextVal.length};
    }
    await closePanel();
    return {ok:!1,error:"unknown_custom_instructions_mode:"+mode};
  }
  if(action==="extract_media"){
    const root=getChatRoot();
    const maxItems=Math.max(1,Math.min(6,Number(pl.maxItems)||4));
    const includeCanvas=pl.includeCanvas!==!1;
    const isExtEl=(el)=>!!(el&&el.closest("#mcp-button-wrapper, #mcp-popover-container, #mcp-input-chips-host, #mcp-input-chips-overlay, .mcp-sidebar"));
    const items=[];
    const warnings=[];
    const bytesToBase64=(u8)=>{
      let bin="";
      const step=0x8000;
      for(let i=0;i<u8.length;i+=step){
        bin+=String.fromCharCode.apply(null,Array.from(u8.subarray(i,i+step)));
      }
      return btoa(bin);
    };
    const fetchAsBase64=async(url,fallbackMime)=>{
      if(!url)return null;
      if(url.startsWith("data:")){
        const comma=url.indexOf(",");
        if(comma>0){
          const head=url.slice(5,comma);
          const mime=head.split(";")[0]||fallbackMime;
          const b64=url.slice(comma+1);
          return {mimeType:mime,dataBase64:b64,sizeBytes:Math.floor(b64.length*0.75)};
        }
      }
      const resp=await fetch(url,{credentials:"include"});
      if(!resp.ok)throw new Error("http_"+resp.status);
      const buf=await resp.arrayBuffer();
      if(buf.byteLength>25*1024*1024)throw new Error("media_exceeds_25MB");
      const mime=(resp.headers&&resp.headers.get("content-type")||fallbackMime||"application/octet-stream").split(";")[0].trim();
      return {mimeType:mime,dataBase64:bytesToBase64(new Uint8Array(buf)),sizeBytes:buf.byteLength};
    };
    const mode=getChannelMode();
    if(includeCanvas&&items.length<maxItems){
      const imm=extractImmersivePanel(mode);
      if(imm.hasImmersivePanel&&imm.immersiveText.length>=20){
        const txt=imm.immersiveText;
        const isHtml=/<!doctype\\s+html|<html[\\s>]/i.test(txt);
        const looksCode=imm.isCode||/^\\s*(?:import\\s+\\{|export\\s+(?:default\\s+)?function|const\\s+\\w+\\s*=)/m.test(txt.slice(0,400));
        const ext=isHtml?"html":(looksCode?"tsx":"md");
        const fname=ext==="md"?"immersive_report.md":("canvas_export."+ext);
        items.push({kind:"canvas",fileName:fname,mimeType:isHtml?"text/html":"text/markdown",sizeBytes:txt.length,textContent:txt,title:imm.immersiveTitle});
      }
    }
    const scopeNodes=mode==="gemini"?Array.from(root.querySelectorAll("model-response")):Array.from(root.querySelectorAll(".bubble:not(.user), [data-turn-role='model']"));
    const targetScope=scopeNodes.length?scopeNodes[scopeNodes.length-1]:root;
    const seenUrls=new Set();
    const mediaEls=[];
    if(targetScope&&typeof targetScope.querySelectorAll==="function"){
      Array.from(targetScope.querySelectorAll("video, audio")).filter(el=>isVis(el)&&!isExtEl(el)).forEach(el=>{
        const src=el.getAttribute("src")||el.currentSrc||(el.querySelector("source")&&el.querySelector("source").getAttribute("src"))||"";
        if(src&&!seenUrls.has(src)){seenUrls.add(src);mediaEls.push({kind:el.tagName.toLowerCase(),src});}
      });
      Array.from(targetScope.querySelectorAll("img")).filter(el=>isVis(el)&&!isExtEl(el)).forEach(el=>{
        const w=Number(el.naturalWidth||el.width||0),h=Number(el.naturalHeight||el.height||0);
        const src=el.currentSrc||el.getAttribute("src")||"";
        if(src&&!seenUrls.has(src)&&(w===0||w>=200)&&(h===0||h>=200)&&!/googleusercontent\\.com\\/a\\//i.test(src)){
          seenUrls.add(src);
          mediaEls.push({kind:"image",src});
        }
      });
    }
    let idx=0;
    for(const m of mediaEls){
      if(items.length>=maxItems)break;
      idx++;
      try{
        const defMime=m.kind==="video"?"video/mp4":(m.kind==="audio"?"audio/mpeg":"image/png");
        const got=await fetchAsBase64(m.src,defMime);
        if(got){
          const extMap={"image/png":"png","image/jpeg":"jpg","image/webp":"webp","video/mp4":"mp4","video/webm":"webm","audio/mpeg":"mp3","audio/mp3":"mp3","audio/wav":"wav","audio/mp4":"m4a"};
          const ext=extMap[got.mimeType]|| (m.kind==="video"?"mp4":m.kind==="audio"?"mp3":"png");
          items.push({kind:m.kind,fileName:"web_"+m.kind+"_"+idx+"."+ext,mimeType:got.mimeType,sizeBytes:got.sizeBytes,dataBase64:got.dataBase64,sourceUrl:m.src.slice(0,240)});
        }
      }catch(err){
        warnings.push("extract_failed("+m.kind+"#"+idx+"): "+(err&&err.message?err.message:String(err)));
      }
    }
    return {ok:!0,channelMode:mode,count:items.length,items,warnings};
  }
  return {ok:!1,error:"unknown_supervisor_action:"+action};
};
try{
  if(!window.__mcpNetRelayInstalled){
    window.__mcpNetRelayInstalled=!0;
    let _lastNetRelayAt=0;
    window.addEventListener("mcp-net-event",(ev)=>{
      try{
        let d=null;
        if(ev&&typeof ev.detail==="string"){try{d=JSON.parse(ev.detail);}catch{}}
        else if(ev&&ev.detail&&typeof ev.detail==="object"){d=ev.detail;}
        if(!d||!d.signal){
          const rawDs=document.documentElement&&document.documentElement.dataset&&document.documentElement.dataset.mcpNetSignal;
          if(rawDs){try{d={signal:JSON.parse(rawDs),fullReplyText:""};}catch{}}
        }
        if(!d||!d.signal)return;
        const ph=String(d.signal.phase||"");
        const now=Date.now();
        if(ph==="streaming"&&now-_lastNetRelayAt<450)return;
        _lastNetRelayAt=now;
        // R2-H3: If completed stream captured thoughtChars from protobuf without JSON reply parts,
        // attach real DOM visible reply length instead of raw wire scaffolding length.
        if(ph==="completed"&&d.signal.thoughtChars>0&&!(d.signal.replyChars>0)){
          try{
            const nodes=document.querySelectorAll("ms-chat-turn, .chat-turn-container, model-response, .model-response-text");
            const lastN=nodes.length?nodes[nodes.length-1]:null;
            const txt=lastN?String(lastN.innerText||lastN.textContent||"").trim():"";
            if(txt.length>0)d.signal.replyChars=txt.length;
          }catch{}
        }
        Promise.resolve(chrome.runtime.sendMessage({type:"supervisor:net_event",signal:d.signal,fullReplyText:d.fullReplyText||""})).catch(()=>{});
      }catch{}
    });
    if(String(location.hostname||"").toLowerCase()==="gemini.google.com"){
      const _pushUsageHb=()=>{
        try{
          const _pn=String(location.pathname||"").toLowerCase();
          if(_pn!=="/usage"&&!_pn.startsWith("/usage/")&&_pn!=="/settings"&&!_pn.startsWith("/settings/"))return;
          __mcpSupervisorHandleCmd("inspect",{summaryOnly:!0}).then((snap)=>{
            if(snap&&snap.ok&&snap.geminiUsageQuota){
              Promise.resolve(chrome.runtime.sendMessage({type:"supervisor:heartbeat",snapshot:snap})).catch(()=>{});
            }
          }).catch(()=>{});
        }catch{}
      };
      setTimeout(_pushUsageHb,1500);
      setInterval(_pushUsageHb,60000);
    }
  }
}catch{}
`;

const ATP_CONTENT_TARGET = 'else if(o.type==="browser-bridge:insert-capture")kC(o.payload),e({success:!0});';
const ATP_CONTENT_REPLACEMENT = `else if(o.type==="browser-bridge:insert-capture")kC(o.payload),e({success:!0});else if(o.type==="supervisor:cmd"){return __mcpSupervisorHandleCmd(o.action,o.payload).then(_res=>e(_res),_err=>e({ok:!1,error:_err instanceof Error?_err.message:String(_err)})),!0;}else if(o.type==="atp:inject"){return(async()=>{try{const _pl=o.payload||{};const _ad=Rn.getState().getActiveAdapter();const _p=(_ad&&(_ad.plugin||_ad.instance))||null;if(!_p||typeof _p.insertText!=="function"){e({ok:!1,error:"no_active_adapter"});return}const _txt=String(_pl.text||"");let _ins=!1;const _pf=typeof ve<"u"?ve.flushing:void 0;if(typeof ve<"u")ve.flushing=!0;try{_ins=await _p.insertText(_txt)!==!1}finally{if(typeof ve<"u")ve.flushing=_pf}let _att=0;if(Array.isArray(_pl.images)&&_pl.images.length>0){const _files=[];for(const _im of _pl.images){if(!_im||!_im.dataBase64)continue;try{const _bin=atob(String(_im.dataBase64).replace(/\\s+/g,"")),_b=new Uint8Array(_bin.length);for(let _k=0;_k<_bin.length;_k++)_b[_k]=_bin.charCodeAt(_k);_files.push(new File([_b],_im.fileName||"atp_pick.png",{type:_im.mimeType||"image/png",lastModified:Date.now()}))}catch{}}if(_files.length>0){if(typeof _p.attachMediaFiles==="function"){if(await _p.attachMediaFiles(_files))_att=_files.length}else if(typeof _p.attachFile==="function"){for(const _f of _files){if(await _p.attachFile(_f))_att++}}}}let _sub=!1;if(_pl.autoSubmit&&_ins&&typeof _p.submitForm==="function"){await new Promise(_r=>setTimeout(_r,180));try{_sub=await _p.submitForm({submissionKind:"user",canProceed:()=>!0})!==!1}catch{}}if(_sub){try{if(window.__atpTurnWatchTimer)clearInterval(window.__atpTurnWatchTimer);const _isBusy=()=>{try{if(window.__mcpWatchdog&&typeof window.__mcpWatchdog.getStatus==="function"&&window.__mcpWatchdog.getStatus().busy)return!0}catch{}const _st=document.querySelectorAll('button.stop-button, button.stop-generating, button[aria-label*="Stop" i], button[aria-label*="停止" i], [data-test-id*="stop"]');for(const _b of _st){if(_b&&_b.isConnected){const _r=_b.getBoundingClientRect();if(_r.width>0&&_r.height>0)return!0}}return!1};let _saw=!1,_idle=0,_t0=Date.now();window.__atpTurnWatchTimer=setInterval(()=>{const _b=_isBusy();if(_b){_saw=!0;_idle=0}else if(_saw||Date.now()-_t0>8000){_idle++;if(_idle>=2){clearInterval(window.__atpTurnWatchTimer);window.__atpTurnWatchTimer=0;try{chrome.runtime.sendMessage({type:"atp:turn_done"})}catch{}}}if(Date.now()-_t0>180000){clearInterval(window.__atpTurnWatchTimer);window.__atpTurnWatchTimer=0}},500)}catch{}}e({ok:!!_ins,site:_p.name||"",inserted:!!_ins,attachedCount:_att,submitted:_sub})}catch(_err){e({ok:!1,error:_err instanceof Error?_err.message:String(_err)})}})(),!0;}`;
replaceExact('Patch 7a+8a (ATP + Supervisor native handlers in content script)', ATP_CONTENT_TARGET, ATP_CONTENT_REPLACEMENT);
replaceExact('Patch 8a-helper (attach __mcpSupervisorHandleCmd)', 'const __mcpInitWatchdog=()=>{', SUPERVISOR_HELPER + '\nconst __mcpInitWatchdog=()=>{');

// Patch 10a: Dampen steady-state connected heartbeat amplification in content script (RT3 fix)
// Prevents repeated background connection:status-changed('connected') heartbeats from triggering
// duplicate Z.emit + 3x/tab forceRefresh=true tools/list + resources/list storms on the 3006 proxy.
const CT_STORM_TARGET = 'handleConnectionStatusChange(r,e){const n=_n.getState();switch(T(`[McpClient] Connection status changed to: ${r}${e?` (${e})`:""}`),r){case"connected":n.setConnected(Date.now()),Z.emit("connection:status-changed",{status:r,error:void 0}),T("[McpClient] Emitted connected status to event bus"),this.getAvailableTools(!0)';
const CT_STORM_REPLACEMENT = 'handleConnectionStatusChange(r,e){const n=_n.getState();switch(T(`[McpClient] Connection status changed to: ${r}${e?` (${e})`:""}`),r){case"connected":if(n.status==="connected"){T("[McpClient] Already connected; skipping duplicate status emit & forced tools refresh");break}n.setConnected(Date.now()),T("[McpClient] Connected state updated (single event bus emit)"),this.getAvailableTools(!1)';
replaceExact('Patch 10a (Dampen content McpClient steady-state tools/list storm)', CT_STORM_TARGET, CT_STORM_REPLACEMENT);

fs.writeFileSync(EXT_BUNDLE, code, 'utf8');
execFileSync(process.execPath, ['--check', EXT_BUNDLE], { stdio: 'inherit' });
console.log('Successfully patched v0.3.0 and syntax-checked:', EXT_BUNDLE);

// Patch 7b: ATP Loopback SSE + Tab Sync Bridge in background.js (connects to webcodex-media-facade 127.0.0.1:17755)
const BG_BUNDLE = path.join(EXT_DIR, 'background.js');
const BG_BACKUP = path.join(BACKUP_DIR, 'background.js.v0.3.0.bak');
let bgCode = '';
const existingBgPristine = findPristineBackupCandidate('background.js.v0.3.0.bak', isPristineBackgroundBundle);
if (existingBgPristine) {
  bgCode = existingBgPristine.text;
  if (path.resolve(existingBgPristine.path) !== path.resolve(BG_BACKUP)) {
    fs.copyFileSync(existingBgPristine.path, BG_BACKUP);
    console.log(`Synced verified pristine background backup into ${BG_BACKUP} (from ${existingBgPristine.path})`);
  }
} else if (fs.existsSync(BG_BUNDLE)) {
  const liveBgText = fs.readFileSync(BG_BUNDLE, 'utf8').replace(/^\uFEFF/, '');
  if (isPristineBackgroundBundle(liveBgText)) {
    fs.copyFileSync(BG_BUNDLE, BG_BACKUP);
    bgCode = liveBgText;
    console.log(`Created verified pristine background backup: ${BG_BACKUP}`);
  } else {
    throw new Error(
      `[Pristine Check] Neither ${BG_BUNDLE} nor ${BG_BACKUP} is an unpatched v0.3.0 background.js ` +
      `(refusing to back up an already-patched file). Pass --backup-dir <dir-with-pristine-v0.3.0-bak>.`
    );
  }
}
if (bgCode) {
  const bgIdx = bgCode.indexOf(BG_ANCHOR);
  if (bgIdx === -1) {
    throw new Error('[Patch 7b] background.js anchor not found');
  }
  const ATP_BG_BRIDGE = `
/* === ATP Native Injection Bridge (127.0.0.1:17755) === */
(function __initAtpBridge() {
  const ATP_BASE = ${JSON.stringify(BRIDGE_URL)};
  const AI_HOST_RE = /(?:^|\\.)(?:gemini\\.google\\.com|aistudio\\.google\\.com|chatgpt\\.com|chat\\.openai\\.com|claude\\.ai|chat\\.deepseek\\.com|kimi\\.com|kimi\\.ai|chat\\.qwen\\.ai|grok\\.com|perplexity\\.ai|chat\\.mistral\\.ai|chat\\.z\\.ai|openrouter\\.ai|t3\\.chat)$/i;
  let sseRunning = false;
  let tabSyncTimer = null;

  function siteFromUrl(u) {
    try {
      const h = new URL(u).hostname.toLowerCase();
      if (h.includes("gemini.google.com")) return "Gemini";
      if (h.includes("aistudio.google.com")) return "AI Studio";
      if (h.includes("chatgpt.com") || h.includes("chat.openai.com")) return "ChatGPT";
      if (h.includes("claude.ai")) return "Claude";
      if (h.includes("deepseek.com")) return "DeepSeek";
      if (h.includes("kimi.")) return "Kimi";
      if (h.includes("qwen.ai")) return "Qwen";
      if (h.includes("grok.com")) return "Grok";
      if (h.includes("perplexity.ai")) return "Perplexity";
      return h;
    } catch { return ""; }
  }

  async function collectAiTabs() {
    const [tabs, wins] = await Promise.all([
      chrome.tabs.query({}),
      chrome.windows.getAll({}).catch(() => []),
    ]);
    const focusedWinIds = new Set(wins.filter(w => w && w.focused).map(w => w.id));
    const rows = [];
    for (const t of tabs) {
      if (!t || typeof t.id !== "number" || !t.url) continue;
      let host = "";
      try { host = new URL(t.url).hostname; } catch { continue; }
      if (!AI_HOST_RE.test(host)) continue;
      rows.push({
        tabId: t.id,
        windowId: t.windowId ?? 0,
        title: (t.title || host).trim(),
        url: t.url,
        site: siteFromUrl(t.url),
        active: !!t.active,
        focused: !!t.active && focusedWinIds.has(t.windowId),
      });
    }
    rows.sort((a, b) => (Number(b.focused) - Number(a.focused)) || (Number(b.active) - Number(a.active)) || a.title.localeCompare(b.title));
    return rows;
  }

  async function syncTabsNow() {
    try {
      const tabs = await collectAiTabs();
      await fetch(ATP_BASE + "/atp/tabs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tabs }),
      });
    } catch {}
  }

  function scheduleTabSync() {
    if (tabSyncTimer) clearTimeout(tabSyncTimer);
    tabSyncTimer = setTimeout(() => { tabSyncTimer = null; syncTabsNow(); }, 250);
  }

  async function postAck(obj) {
    try {
      await fetch(ATP_BASE + "/atp/ack", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(obj),
      });
    } catch {}
  }

  async function handleInjectEvent(payload) {
    const reqId = String(payload && payload.requestId || "");
    try {
      const tabs = await collectAiTabs();
      if (tabs.length === 0) {
        await postAck({ requestId: reqId, ok: false, error: "no_ai_tabs_open" });
        return;
      }
      let target = null;
      if (typeof payload.tabId === "number") {
        target = tabs.find(t => t.tabId === payload.tabId) || null;
      }
      if (!target && payload.targetTitle) {
        const needle = String(payload.targetTitle).toLowerCase();
        target = tabs.find(t => t.title.toLowerCase().includes(needle) || needle.includes(t.title.toLowerCase())) || null;
      }
      if (!target) target = tabs[0];
      const resp = await chrome.tabs.sendMessage(target.tabId, {
        type: "atp:inject",
        expectResponse: true,
        payload,
      });
      await postAck({
        requestId: reqId,
        ok: !!(resp && resp.ok),
        tabId: target.tabId,
        tabTitle: target.title,
        site: (resp && resp.site) || target.site,
        inserted: !!(resp && resp.inserted),
        attachedCount: (resp && resp.attachedCount) || 0,
        submitted: !!(resp && resp.submitted),
        error: resp && resp.error ? String(resp.error) : undefined,
      });
    } catch (err) {
      await postAck({
        requestId: reqId,
        ok: false,
        error: err instanceof Error ? err.message : String(err),
      });
    }
  }

  async function postSupAck(obj) {
    try {
      await fetch(ATP_BASE + "/supervisor/ack", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(obj),
      });
    } catch {}
  }

  function sendTabMsgTimeout(tabId, msg, timeoutMs = 2000) {
    return new Promise((resolve) => {
      let done = false;
      const timer = setTimeout(() => {
        if (!done) { done = true; resolve({ ok: false, error: "tab_timeout" }); }
      }, timeoutMs);
      chrome.tabs.sendMessage(tabId, msg).then((resp) => {
        if (!done) { done = true; clearTimeout(timer); resolve(resp || { ok: false, error: "empty_response" }); }
      }).catch((err) => {
        if (!done) { done = true; clearTimeout(timer); resolve({ ok: false, error: err instanceof Error ? err.message : String(err) }); }
      });
    });
  }

  async function waitTabComplete(tabId, maxMs = 12000) {
    const start = Date.now();
    while (Date.now() - start < maxMs) {
      try {
        const t = await chrome.tabs.get(tabId);
        if (t && t.status === "complete") return t;
      } catch {
        return null;
      }
      await new Promise(r => setTimeout(r, 300));
    }
    try { return await chrome.tabs.get(tabId); } catch { return null; }
  }

  function isSupervisorTargetTab(t) {
    return !!(t && (t.site === "Gemini" || t.site === "AI Studio"));
  }

  async function handleSupervisorCmd(cmd) {
    const reqId = String(cmd && cmd.requestId || "");
    const action = String(cmd && cmd.action || "");
    const payload = (cmd && cmd.payload && typeof cmd.payload === "object") ? cmd.payload : {};
    try {
      if (action === "list_workers") {
        const allTabs = await collectAiTabs();
        const targets = allTabs.filter(isSupervisorTargetTab);
        const workers = await Promise.all(targets.map(async (t) => {
          const snap = await sendTabMsgTimeout(t.tabId, {
            type: "supervisor:cmd",
            expectResponse: true,
            action: "inspect",
            payload: { summaryOnly: true },
          }, 4000);
          if (snap && snap.ok) {
            return { ...t, responsive: true, ...snap, site: t.site };
          }
          return {
            ...t,
            responsive: false,
            state: "offline_or_crashed",
            error: (snap && snap.error) || "unresponsive",
          };
        }));
        await postSupAck({ requestId: reqId, ok: true, workers, totalAiTabs: allTabs.length });
        return;
      }

      if (action === "open_worker") {
        const ch = String(payload.channel || "").toLowerCase();
        const url = String(payload.url || "").trim() || (
          ch === "aistudio_build" ? "https://aistudio.google.com/apps" :
          ch === "gemini" ? "https://gemini.google.com/app" :
          "https://aistudio.google.com/apps"
        );
        if (!/^https:\\/\\/(?:gemini\\.google\\.com|aistudio\\.google\\.com)(?:\\/|$)/i.test(url)) {
          await postSupAck({ requestId: reqId, ok: false, error: "disallowed_worker_url" });
          return;
        }
        const bg = payload.background !== false;
        let targetWindowId = (typeof payload.windowId === "number" && Number.isFinite(payload.windowId) && payload.windowId > 0) ? payload.windowId : undefined;
        if (targetWindowId === undefined) {
          const existing = (await collectAiTabs()).filter(isSupervisorTargetTab);
          const wantSite = ch === "gemini" ? "Gemini" : "AI Studio";
          const match = existing.find(t => t.site === wantSite && t.active) || existing.find(t => t.site === wantSite);
          if (match && typeof match.windowId === "number") targetWindowId = match.windowId;
        }
        const createOpts = { url, active: !bg };
        if (typeof targetWindowId === "number") createOpts.windowId = targetWindowId;
        const created = await chrome.tabs.create(createOpts);
        const loaded = created && typeof created.id === "number" ? await waitTabComplete(created.id, 12000) : created;
        scheduleTabSync();
        await postSupAck({
          requestId: reqId,
          ok: !!(created && typeof created.id === "number"),
          tabId: created ? created.id : null,
          url: (loaded && loaded.url) || url,
          title: (loaded && loaded.title) || "",
          status: (loaded && loaded.status) || "loading",
        });
        return;
      }

      if (action === "reload_worker" || action === "close_worker" || action === "focus_worker" || action === "new_session" || action === "new_app") {
        const tabId = Number(cmd.tabId);
        if (!Number.isFinite(tabId) || tabId <= 0) {
          await postSupAck({ requestId: reqId, ok: false, error: "invalid_tab_id" });
          return;
        }
        const allowedTabs = (await collectAiTabs()).filter(isSupervisorTargetTab);
        const tabInfo = allowedTabs.find(t => t.tabId === tabId);
        if (!tabInfo) {
          await postSupAck({ requestId: reqId, ok: false, error: "tab_not_allowed_ai_worker", tabId });
          return;
        }
        if (action === "new_session") {
          const isBuildApp = /^AI\\s*Studio$/i.test(String(tabInfo.site || "")) && /\\/(?:app\\/)?apps\\/[^/?#]+/i.test(String(tabInfo.url || ""));
          if (isBuildApp && !payload.forceNewApp && !payload.url) {
            const resp = await sendTabMsgTimeout(tabId, {
              type: "supervisor:cmd",
              expectResponse: true,
              action: "intervene",
              payload: { interveneAction: "new_chat" },
            }, 14000);
            if (resp && resp.ok) {
              scheduleTabSync();
              await postSupAck({
                requestId: reqId,
                ok: true,
                tabId,
                inPlaceReset: true,
                ...resp,
              });
              return;
            }
            await postSupAck({
              requestId: reqId,
              ok: false,
              tabId,
              error: (resp && resp.error) || "in_app_new_chat_failed",
              hint: "In-app '+' New chat failed; do NOT silently create a new applet. Inspect the tab or call action='new_app' ONLY when starting a brand-new project.",
              detail: resp || null,
            });
            return;
          }
          const nextUrl = String(payload.url || "").trim() || (
            tabInfo.site === "Gemini" ? "https://gemini.google.com/app" : "https://aistudio.google.com/apps"
          );
          if (!/^https:\\/\\/(?:gemini\\.google\\.com|aistudio\\.google\\.com)(?:\\/|$)/i.test(nextUrl)) {
            await postSupAck({ requestId: reqId, ok: false, error: "disallowed_worker_url" });
            return;
          }
          const prevUrl = String(tabInfo.url || "");
          await chrome.tabs.update(tabId, { url: nextUrl });
          const loaded = await waitTabComplete(tabId, 12000);
          let verifiedReset = true;
          let finalUrl = (loaded && loaded.url) || nextUrl;
          let finalTurns = 0;
          if (tabInfo.site === "Gemini") {
            await new Promise((r) => setTimeout(r, 650));
            const chk = await sendTabMsgTimeout(tabId, {
              type: "supervisor:cmd",
              expectResponse: true,
              action: "inspect",
              payload: { summaryOnly: true },
            }, 4000).catch(() => null);
            if (chk && chk.ok) {
              finalUrl = String(chk.url || finalUrl);
              finalTurns = Number(chk.turnCount || 0);
              const bouncedOld = prevUrl && /\\/app\\/[^/?#]+/i.test(prevUrl) && finalUrl === prevUrl;
              if (bouncedOld || finalTurns > 0) {
                verifiedReset = false;
              }
            }
          }
          scheduleTabSync();
          await postSupAck({
            requestId: reqId,
            ok: true,
            tabId,
            url: finalUrl,
            title: (loaded && loaded.title) || "",
            status: (loaded && loaded.status) || "loading",
            inPlaceReset: verifiedReset,
            verifiedReset,
            turnCountAfter: finalTurns,
          });
          return;
        }
        if (action === "new_app") {
          const nextUrl = String(payload.url || "").trim() || (
            tabInfo.site === "Gemini" ? "https://gemini.google.com/app" : "https://aistudio.google.com/apps"
          );
          if (!/^https:\\/\\/(?:gemini\\.google\\.com|aistudio\\.google\\.com)(?:\\/|$)/i.test(nextUrl)) {
            await postSupAck({ requestId: reqId, ok: false, error: "disallowed_worker_url" });
            return;
          }
          await chrome.tabs.update(tabId, { url: nextUrl });
          const loaded = await waitTabComplete(tabId, 12000);
          scheduleTabSync();
          await postSupAck({
            requestId: reqId,
            ok: true,
            tabId,
            mode: "new_app_landing",
            url: (loaded && loaded.url) || nextUrl,
            title: (loaded && loaded.title) || "",
            status: (loaded && loaded.status) || "loading",
            inPlaceReset: true,
          });
          return;
        }
        if (action === "reload_worker") {
          await chrome.tabs.reload(tabId);
          const loaded = await waitTabComplete(tabId, 12000);
          scheduleTabSync();
          await postSupAck({
            requestId: reqId,
            ok: true,
            tabId,
            url: (loaded && loaded.url) || "",
            title: (loaded && loaded.title) || "",
            status: (loaded && loaded.status) || "reloading",
          });
          return;
        }
        if (action === "close_worker") {
          await chrome.tabs.remove(tabId);
          scheduleTabSync();
          await postSupAck({ requestId: reqId, ok: true, tabId, closed: true });
          return;
        }
        const t = await chrome.tabs.update(tabId, { active: true });
        if (t && typeof t.windowId === "number") {
          try { await chrome.windows.update(t.windowId, { focused: true }); } catch {}
        }
        await postSupAck({ requestId: reqId, ok: true, tabId, focused: true });
        return;
      }

      if (action === "reload_extension") {
        await postSupAck({ requestId: reqId, ok: true, reloading: true });
        setTimeout(() => { try { chrome.runtime.reload(); } catch {} }, 150);
        return;
      }

      if (action === "inspect" || action === "dispatch" || action === "intervene" || action === "custom_instructions" || action === "extract_media" || action === "read_full_reply") {
        const tabId = Number(cmd.tabId);
        if (!Number.isFinite(tabId) || tabId <= 0) {
          await postSupAck({ requestId: reqId, ok: false, error: "invalid_tab_id" });
          return;
        }
        const allowedTabs = (await collectAiTabs()).filter(isSupervisorTargetTab);
        if (!allowedTabs.some(t => t.tabId === tabId)) {
          await postSupAck({ requestId: reqId, ok: false, error: "tab_not_allowed_ai_worker", tabId });
          return;
        }
        const timeoutMs = action === "extract_media" ? 42000 : (action === "dispatch" ? 26000 : (action === "intervene" ? ((payload && payload.interveneAction === "select_model") ? 40000 : 22000) : 14000));
        const resp = await sendTabMsgTimeout(tabId, {
          type: "supervisor:cmd",
          expectResponse: true,
          action,
          payload,
        }, timeoutMs);
        await postSupAck({ requestId: reqId, tabId, ...(resp || { ok: false, error: "no_response" }) });
        return;
      }

      await postSupAck({ requestId: reqId, ok: false, error: "unknown_action:" + action });
    } catch (err) {
      await postSupAck({
        requestId: reqId,
        ok: false,
        error: err instanceof Error ? err.message : String(err),
      });
    }
  }

  async function connectSseLoop() {
    if (sseRunning) return;
    sseRunning = true;
    try {
      await syncTabsNow();
      const res = await fetch(ATP_BASE + "/atp/events", {
        headers: { Accept: "text/event-stream" },
        cache: "no-store",
      });
      if (!res.ok || !res.body) throw new Error("HTTP " + res.status);
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        for (;;) {
          const lfIdx = buf.indexOf("\\n\\n");
          const crlfIdx = buf.indexOf("\\r\\n\\r\\n");
          if (lfIdx === -1 && crlfIdx === -1) break;
          const useCrlf = crlfIdx !== -1 && (lfIdx === -1 || crlfIdx < lfIdx);
          const idx = useCrlf ? crlfIdx : lfIdx;
          const sep = useCrlf ? 4 : 2;
          const block = buf.slice(0, idx);
          buf = buf.slice(idx + sep);
          let evt = "message";
          const dataLines = [];
          for (const line of block.split(/\\r?\\n/)) {
            if (line.startsWith("event:")) evt = line.slice(6).trim();
            else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
          }
          if (evt === "atp_inject" && dataLines.length > 0) {
            try {
              const payload = JSON.parse(dataLines.join("\\n"));
              handleInjectEvent(payload);
            } catch {}
          } else if (evt === "supervisor_cmd" && dataLines.length > 0) {
            try {
              const cmd = JSON.parse(dataLines.join("\\n"));
              handleSupervisorCmd(cmd);
            } catch {}
          }
        }
      }
    } catch {
      // facade offline or restarting; periodic timer will reconnect cleanly
    } finally {
      sseRunning = false;
    }
  }

  const _netSeqByTab = new Map();
  const _netChainByTab = new Map();
  function enqueueNetEvent(tabId, signal, fullReplyText) {
    const prev = _netChainByTab.get(tabId) || Promise.resolve();
    const nextTask = prev.then(async () => {
      const key = "mcp.netSeq." + tabId;
      let cur = _netSeqByTab.get(tabId);
      if (typeof cur !== "number") {
        try {
          const stored = chrome.storage && chrome.storage.session ? await chrome.storage.session.get(key) : null;
          cur = stored && typeof stored[key] === "number" ? stored[key] : 0;
        } catch {
          cur = 0;
        }
      }
      const seq = cur + 1;
      _netSeqByTab.set(tabId, seq);
      try {
        if (chrome.storage && chrome.storage.session) {
          chrome.storage.session.set({ [key]: seq }).catch(() => {});
        }
      } catch {}
      const origPageSeq = typeof signal.pageSeq === "number" ? signal.pageSeq : (typeof signal.eventSeq === "number" ? signal.eventSeq : 0);
      const sig = { ...signal, pageSeq: origPageSeq, bridgeSeq: seq, eventSeq: seq };
      await fetch(ATP_BASE + "/supervisor/net_event", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          tabId,
          bridgeSeq: seq,
          eventSeq: seq,
          signal: sig,
          fullReplyText: typeof fullReplyText === "string" ? fullReplyText : "",
        }),
      }).catch(() => {});
    }).catch(() => {});
    _netChainByTab.set(tabId, nextTask);
  }

  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    if (msg && msg.type === "atp:turn_done") {
      fetch(ATP_BASE + "/atp/turn_done", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ts: Date.now() }),
      }).catch(() => {});
      try { sendResponse({ ok: true }); } catch {}
      return false;
    }
    if (msg && msg.type === "supervisor:net_event") {
      const tid = sender && sender.tab && typeof sender.tab.id === "number" ? sender.tab.id : 0;
      if (tid > 0 && msg.signal && typeof msg.signal === "object") {
        enqueueNetEvent(tid, msg.signal, msg.fullReplyText || "");
      }
      try { sendResponse({ ok: true }); } catch {}
      return false;
    }
    if (msg && msg.type === "supervisor:heartbeat") {
      const tid = sender && sender.tab && typeof sender.tab.id === "number" ? sender.tab.id : 0;
      if (tid > 0 && msg.snapshot && typeof msg.snapshot === "object") {
        fetch(ATP_BASE + "/supervisor/heartbeat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ tabId: tid, ...msg.snapshot }),
        }).catch(() => {});
      }
      try { sendResponse({ ok: true }); } catch {}
      return false;
    }
  });
  chrome.tabs.onUpdated.addListener((_id, info) => { if (info.status === "complete" || info.title || info.url) scheduleTabSync(); });
  chrome.tabs.onActivated.addListener(() => scheduleTabSync());
  chrome.tabs.onRemoved.addListener(() => scheduleTabSync());
  if (chrome.windows && chrome.windows.onFocusChanged) {
    chrome.windows.onFocusChanged.addListener(() => scheduleTabSync());
  }
  setInterval(() => {
    if (!sseRunning) connectSseLoop();
    else syncTabsNow();
  }, 10000);
  try {
    chrome.alarms.create("mcp-supervisor-keepalive", { periodInMinutes: 1 });
    chrome.alarms.onAlarm.addListener((al) => {
      if (al && al.name === "mcp-supervisor-keepalive") {
        if (!sseRunning) connectSseLoop();
        else syncTabsNow();
      }
    });
  } catch {}
  connectSseLoop();
})();
`;
  bgCode = bgCode.slice(0, bgIdx) + ATP_BG_BRIDGE + '\n' + bgCode.slice(bgIdx);
  // Patch 10b: Stop 15s steady-state Nt(true) broadcast storm on unchanged connected state (RT3 fix)
  const BG_STORM_TARGET = 'else e === t && Nt(t);';
  const bgStormIdx = bgCode.indexOf(BG_STORM_TARGET);
  if (bgStormIdx !== -1 && bgCode.indexOf(BG_STORM_TARGET, bgStormIdx + BG_STORM_TARGET.length) === -1) {
    bgCode = bgCode.slice(0, bgStormIdx) + 'else if (e === t && !t) Nt(t);' + bgCode.slice(bgStormIdx + BG_STORM_TARGET.length);
    console.log(`Applied Patch 10b (Dampen background 15s steady-state connected broadcast) @ ${bgStormIdx}`);
  }
  fs.writeFileSync(BG_BUNDLE, bgCode, 'utf8');
  execFileSync(process.execPath, ['--check', BG_BUNDLE], { stdio: 'inherit' });
  console.log('Applied Patch 7b (ATP loopback SSE bridge) & syntax-checked:', BG_BUNDLE);
}

// =========================================================================
// Patch 9: MAIN-world read-only XHR/fetch token tap for AI Studio Build
// Captures exact server-side token usage from LoadCodeAssistantInteractionHistory
// and StreamRunAgentTask without making extra API calls or consuming quota.
// =========================================================================
{
  const extRootDir = path.dirname(path.dirname(EXT_BUNDLE));
  const tapPath = path.join(extRootDir, 'content', 'token_tap_main.js');
  const manifestPath = path.join(extRootDir, 'manifest.json');

  const TOKEN_TAP_MAIN_JS = `/* MCP SuperAssistant G — MAIN-world read-only NetworkStreamTap + Token Usage Tap (AI Studio Build & Gemini Web) */
(() => {
  if (window.__mcpTokenTapInstalled) return;
  window.__mcpTokenTapInstalled = true;

  // Set window.__mcpNetTapMode = "token_only" to instantly roll back to Patch-9 token-only behavior.
  const isNetTapEnabled = () => String(window.__mcpNetTapMode || 'full').toLowerCase() !== 'token_only';

  const HISTORY_RE = /alkalimakersuite.*LoadCodeAssistantInteractionHistory/i;
  // Track ONLY generation/creation RPCs for stream lifecycle (exclude generic UI batchexecute & history reads)
  const STREAM_RE = /(?:alkalimakersuite.*(?:StreamRunAgentTask|CodeAssistantOffline|CreateApplet|GenerateContent)|(?:BardFrontendService\\/|BardChatUi\\/[^\\s?]*\\/)StreamGenerate)/i;
  const RPC_RE = /(?:alkalimakersuite.*(?:LoadCodeAssistantInteractionHistory|StreamRunAgentTask|CodeAssistantOffline|CreateApplet|GenerateContent)|(?:BardFrontendService\\/|BardChatUi\\/[^\\s?]*\\/)StreamGenerate)/i;
  // Verified live against MakerSuiteService/LoadCodeAssistantInteractionHistory:
  //   Turn 1: "models/gemini-4-hydrogen",null,["16141","133"]           -> uncached=16141, out=133, cached=0   (total=16141)
  //   Turn 2: "models/gemini-4-hydrogen",null,["13871","23","2597"]     -> uncached=13871, out=23,  cached=2597 (total=16468)
  //   Turn 47:"models/gemini-4-hydrogen",null,["21617","5459","129411"] -> uncached=21617, out=5459,cached=129411(total=151028)
  const PROTO_USAGE_RE = /"(models\\/[a-z0-9._-]+)"\\s*,\\s*(?:null|"[^"]*"|\\d+)\\s*,\\s*\\[\\s*"?(\\d{2,9})"?(?:\\s*,\\s*"?(\\d{1,9})"?(?:\\s*,\\s*"?(\\d{1,9})"?)?)?\\s*\\]/gi;
  const JSON_PROMPT_RE = /"promptTokenCount"\\s*:\\s*"?(\\d{2,9})"?/gi;
  const JSON_CAND_RE = /"candidatesTokenCount"\\s*:\\s*"?(\\d{1,9})"?/gi;
  const JSON_CACHED_RE = /"cachedContentTokenCount"\\s*:\\s*"?(\\d{1,9})"?/gi;
  const JSON_THOUGHTS_RE = /"thoughtsTokenCount"\\s*:\\s*"?(\\d{1,9})"?/gi;
  const JSON_TOOL_RE = /"toolUsePromptTokenCount"\\s*:\\s*"?(\\d{1,9})"?/gi;
  const JSON_THOUGHT_PART_RE = /"text"\\s*:\\s*"((?:\\\\.|[^"\\\\]){1,12000})"[^\\{\\}]{0,120}"thought"\\s*:\\s*true/gi;
  const JSON_THOUGHT_PART_REV_RE = /"thought"\\s*:\\s*true[^\\{\\}]{0,120}"text"\\s*:\\s*"((?:\\\\.|[^"\\\\]){1,12000})"/gi;
  const JSON_ANY_TEXT_PART_RE = /"text"\\s*:\\s*"((?:\\\\.|[^"\\\\]){1,24000})"/g;
  const PROTO_THOUGHT_PART_RE = /\\[\\s*(?:null|\\d+)\\s*,\\s*"((?:\\\\.|[^"\\\\]){1,12000})"(?:\\s*,\\s*(?:null|"[^"]*"|\\d+|\\[[^\\]]*\\]|\\{[^\\}]*\\}|true|false)){9,11}\\s*,\\s*true\\s*[,\\]]/gi;
  const PROTO_REPLY_PART_RE = /\\[\\s*(?:null|\\d+)\\s*,\\s*"((?:\\\\.|[^"\\\\]){1,24000})"(?:\\s*,\\s*(?:null|"[^"]*"|\\d+|\\[[^\\]]*\\]|\\{[^\\}]*\\}|true|false)){9,11}\\s*,\\s*(?:false|null)\\s*[,\\]]/gi;

  let lastHistoryReq = null;
  let lastRefreshAt = 0;
  let latestAuthHeaders = {};
  let latestStreamModel = '';
  let localNetSeq = 0;
  let nextStreamId = 0;
  // Map<streamId, { rpcMethod, startedAt, finalize }> so we can prune stale streams & finalize stuck XHRs (R2-H11)
  const inflightStreams = new Map();
  const MODEL_NAME_RE = /"(models\\/gemini-[a-z0-9._-]+)"/gi;

  const estimateThoughtReplyChars = (text) => {
    if (!text || text.length < 16) return { thoughtChars: 0, replyChars: 0 };
    const scan = text.length > 600000 ? text.slice(-600000) : text;
    let thoughtChars = 0;
    let replyChars = 0;
    try {
      let m;
      const thoughtSeen = new Set();
      for (const re of [JSON_THOUGHT_PART_RE, JSON_THOUGHT_PART_REV_RE, PROTO_THOUGHT_PART_RE]) {
        re.lastIndex = 0;
        let guard = 0;
        while ((m = re.exec(scan)) !== null && guard < 400) {
          guard += 1;
          const s = m[1] || '';
          const key = s.slice(0, 64) + ':' + s.length;
          if (!thoughtSeen.has(key)) {
            thoughtSeen.add(key);
            thoughtChars += s.length;
          }
        }
      }
      // R2-H3: Measure ONLY structured non-thought text parts — NEVER raw wire scaffolding length!
      const replySeen = new Set();
      for (const re of [JSON_ANY_TEXT_PART_RE, PROTO_REPLY_PART_RE]) {
        re.lastIndex = 0;
        let guard = 0;
        while ((m = re.exec(scan)) !== null && guard < 600) {
          guard += 1;
          const s = m[1] || '';
          const key = s.slice(0, 64) + ':' + s.length;
          if (!thoughtSeen.has(key) && !replySeen.has(key)) {
            replySeen.add(key);
            replyChars += s.length;
          }
        }
      }
    } catch {}
    return { thoughtChars, replyChars };
  };

  const extractUrlStr = (input) => {
    if (typeof input === 'string') return input;
    if (typeof URL !== 'undefined' && input instanceof URL) return input.href;
    if (input && typeof input.url === 'string') return input.url;
    if (input && typeof input.href === 'string') return input.href;
    return '';
  };

  const extractBodyStr = (body) => {
    if (typeof body === 'string') return body;
    if (typeof URLSearchParams !== 'undefined' && body instanceof URLSearchParams) return body.toString();
    return '';
  };

  const extractRpcName = (url) => {
    const m = String(url || '').match(/\\/([A-Za-z0-9_]+)(?:\\?|$)/);
    return m ? m[1] : 'ai_rpc';
  };

  const detectQuotaHint = (status, bodyText) => {
    const txt = String(bodyText || '');
    const low = txt.toLowerCase();
    if (status === 429 || /quota|rate[_\\s-]?limit|resource_exhausted|reached your (?:daily|usage) limit|每日限额|配额已用完/i.test(txt)) {
      let kind = 'short';
      if (/daily|per_day|perday|try again tomorrow|每日限额/i.test(low)) kind = 'daily';
      else if (/per_min|perminute|rpm|tpm/i.test(low)) kind = 'minute';
      else if (/resets?\\s+in|reached your usage limit/i.test(low)) kind = 'plan';
      else if (/limit:\\s*0\\b/i.test(low)) kind = 'zero_limit';
      return { quotaKind: kind, quotaDetail: txt.slice(0, 280) };
    }
    return { quotaKind: '', quotaDetail: '' };
  };

  const hasActivePrimaryStream = (excludeId) => {
    const now = Date.now();
    for (const [id, meta] of inflightStreams.entries()) {
      if (now - Number((meta && meta.startedAt) || 0) > 180000) {
        inflightStreams.delete(id);
        continue;
      }
      if (id !== excludeId) return true;
    }
    return false;
  };

  const publishNetSignal = (sig, fullReplyText = '') => {
    if (!isNetTapEnabled()) return;
    try {
      // Do not clobber active streaming state when an overlapping background RPC (e.g. CodeAssistantOffline)
      // completes (H14c), but NEVER drop StreamRunAgentTask's own completion (R2-H11).
      if (sig.phase === 'completed' && sig.rpcMethod !== 'StreamRunAgentTask' && hasActivePrimaryStream(sig.streamId || 0)) return;
      localNetSeq += 1;
      const payload = {
        source: 'main_tap',
        rpcMethod: sig.rpcMethod || '',
        phase: sig.phase || 'unknown',
        httpStatus: typeof sig.httpStatus === 'number' ? sig.httpStatus : null,
        retryAfterSec: typeof sig.retryAfterSec === 'number' ? sig.retryAfterSec : null,
        quotaKind: sig.quotaKind || '',
        quotaDetail: sig.quotaDetail || '',
        bytesReceived: Math.max(0, Number(sig.bytesReceived || 0)),
        lastChunkAt: Number(sig.lastChunkAt || 0),
        streamCompletedAt: Number(sig.streamCompletedAt || 0),
        fullReplyLen: fullReplyText ? fullReplyText.length : Math.max(0, Number(sig.fullReplyLen || 0)),
        pageSeq: localNetSeq,
        eventSeq: localNetSeq,
        requestSizeBytes: Math.max(0, Number(sig.requestSizeBytes || 0)),
        errorMessage: sig.errorMessage || '',
      };
      if (sig.usage && typeof sig.usage === 'object') payload.usage = sig.usage;
      if (typeof sig.durationMs === 'number' && sig.durationMs >= 0) payload.durationMs = Math.round(sig.durationMs);
      if (typeof sig.thoughtChars === 'number' && sig.thoughtChars > 0) payload.thoughtChars = Math.round(sig.thoughtChars);
      if (typeof sig.replyChars === 'number' && sig.replyChars > 0) payload.replyChars = Math.round(sig.replyChars);
      if (typeof sig.streamId === 'number' && sig.streamId > 0) payload.streamId = sig.streamId;
      if (sig.model) payload.model = String(sig.model);
      if (document.documentElement && payload.phase !== 'usage_update') {
        document.documentElement.dataset.mcpNetSignal = JSON.stringify(payload);
      }
      window.dispatchEvent(new CustomEvent('mcp-net-event', { detail: JSON.stringify({ signal: payload, fullReplyText: fullReplyText || '' }) }));
    } catch {}
  };

  const isFreshAuthHeader = (k) => /^(?:authorization|x-goog-|x-browser-|x-client-|x-origin|x-referer)/i.test(String(k || ''));

  const absorbFreshHeaders = (hdrs) => {
    if (!hdrs) return;
    try {
      const entries = (typeof Headers !== 'undefined' && hdrs instanceof Headers)
        ? Array.from(hdrs.entries())
        : (Array.isArray(hdrs) ? hdrs : Object.entries(hdrs));
      for (const [k, v] of entries) {
        if (isFreshAuthHeader(k) && v) latestAuthHeaders[String(k).toLowerCase()] = [String(k), String(v)];
      }
    } catch {}
  };

  const publishStreamModelFromRequest = (reqBody) => {
    if (!reqBody || typeof reqBody !== 'string' || !document.documentElement) return;
    try {
      // Only inspect the leading RPC metadata header (first 2KB), never assistant reply prose.
      const head = reqBody.length > 2048 ? reqBody.slice(0, 2048) : reqBody;
      MODEL_NAME_RE.lastIndex = 0;
      const m = MODEL_NAME_RE.exec(head);
      if (m && m[1]) {
        latestStreamModel = m[1];
        document.documentElement.dataset.mcpStreamModel = JSON.stringify({
          model: m[1],
          appletId: currentAppletId(),
          ts: Date.now(),
        });
      }
    } catch {}
  };

  const markExistingUsageStale = (statusCode) => {
    if (!document.documentElement || !document.documentElement.dataset) return;
    try {
      const raw = document.documentElement.dataset.mcpTokenUsage;
      if (!raw) return;
      const obj = JSON.parse(raw);
      if (obj && typeof obj === 'object') {
        obj.stale = true;
        obj.lastRefreshStatus = statusCode;
        document.documentElement.dataset.mcpTokenUsage = JSON.stringify(obj);
      }
    } catch {}
  };

  window.addEventListener('mcp-token-tap-reset', () => {
    lastHistoryReq = null;
    lastRefreshAt = 0;
    try {
      if (document.documentElement) {
        document.documentElement.removeAttribute('data-mcp-token-usage');
        document.documentElement.removeAttribute('data-mcp-stream-model');
        document.documentElement.removeAttribute('data-mcp-net-signal');
      }
      publishNetSignal({ rpcMethod: 'reset', phase: 'idle', httpStatus: null });
    } catch {}
  });

  const currentAppletId = () => {
    try {
      const m = String(location.pathname || '').match(/\\/(?:app\\/)?apps\\/([^/?#]+)/i);
      return m ? m[1] : '';
    } catch { return ''; }
  };

  const parseUsageFromText = (text, url) => {
    if (!text || text.length < 24) return null;
    // Scan up to 1.5MB from tail so long Build histories (turn 66-102+) never clip token tuples
    const scan = text.length > 1500000 ? text.slice(-1500000) : text;
    let lastProto = null;
    PROTO_USAGE_RE.lastIndex = 0;
    let m;
    while ((m = PROTO_USAGE_RE.exec(scan)) !== null) {
      const uncached = Number(m[2]);
      const outTok = m[3] !== undefined ? Number(m[3]) : null;
      const cached = m[4] !== undefined ? Number(m[4]) : 0;
      const totalPrompt = uncached + (Number.isFinite(cached) ? cached : 0);
      if (Number.isFinite(totalPrompt) && totalPrompt >= 10 && totalPrompt <= 5000000) {
        lastProto = {
          model: m[1],
          promptTokens: totalPrompt,
          uncachedInputTokens: uncached,
          cachedInputTokens: Number.isFinite(cached) ? cached : 0,
          outputTokens: outTok,
        };
      }
    }
    if (lastProto) {
      return {
        ...lastProto,
        appletId: currentAppletId(),
        rpc: extractRpcName(url),
        ts: Date.now(),
      };
    }
    let lastPrompt = null;
    JSON_PROMPT_RE.lastIndex = 0;
    while ((m = JSON_PROMPT_RE.exec(scan)) !== null) {
      const v = Number(m[1]);
      if (Number.isFinite(v) && v >= 10 && v <= 5000000) lastPrompt = v;
    }
    if (lastPrompt !== null) {
      let lastCand = null;
      let lastCached = 0;
      let lastThoughts = 0;
      let lastToolToks = 0;
      JSON_CAND_RE.lastIndex = 0;
      while ((m = JSON_CAND_RE.exec(scan)) !== null) lastCand = Number(m[1]);
      JSON_CACHED_RE.lastIndex = 0;
      while ((m = JSON_CACHED_RE.exec(scan)) !== null) lastCached = Number(m[1]);
      JSON_THOUGHTS_RE.lastIndex = 0;
      while ((m = JSON_THOUGHTS_RE.exec(scan)) !== null) lastThoughts = Number(m[1]);
      JSON_TOOL_RE.lastIndex = 0;
      while ((m = JSON_TOOL_RE.exec(scan)) !== null) lastToolToks = Number(m[1]);
      return {
        model: latestStreamModel || '',
        promptTokens: lastPrompt,
        uncachedInputTokens: Math.max(0, lastPrompt - lastCached),
        cachedInputTokens: lastCached,
        outputTokens: lastCand,
        thoughtsTokens: lastThoughts,
        toolUsePromptTokens: lastToolToks,
        appletId: currentAppletId(),
        rpc: extractRpcName(url),
        ts: Date.now(),
      };
    }
    return null;
  };

  const publishUsage = (usage) => {
    if (!usage || !document.documentElement) return;
    try {
      document.documentElement.dataset.mcpTokenUsage = JSON.stringify(usage);
    } catch {}
  };

  const refreshHistoryReadOnly = () => {
    try {
      if (!lastHistoryReq || !lastHistoryReq.url || !lastHistoryReq.body) return;
      const curApp = currentAppletId();
      if (lastHistoryReq.appletId && curApp && lastHistoryReq.appletId !== curApp) return;
      const now = Date.now();
      if (now - lastRefreshAt < 2500) return;
      lastRefreshAt = now;
      const req = new XMLHttpRequest();
      req.__mcpInternalRefresh = true;
      origOpen.call(req, lastHistoryReq.method || 'POST', lastHistoryReq.url, true);
      if (lastHistoryReq.withCredentials) req.withCredentials = true;
      const merged = {};
      for (const [k, v] of Object.entries(lastHistoryReq.headers || {})) {
        merged[String(k).toLowerCase()] = [k, v];
      }
      for (const [lk, pair] of Object.entries(latestAuthHeaders || {})) {
        merged[lk] = pair;
      }
      for (const [, [k, v]] of Object.entries(merged)) {
        try { origSetHeader.call(req, k, v); } catch {}
      }
      req.addEventListener('load', () => {
        try {
          if (req.status >= 200 && req.status < 300 && typeof req.responseText === 'string') {
            const usage = parseUsageFromText(req.responseText, lastHistoryReq.url);
            if (usage) {
              usage.stale = false;
              publishUsage(usage);
              publishNetSignal({
                rpcMethod: extractRpcName(lastHistoryReq.url),
                phase: 'usage_update',
                httpStatus: req.status || 200,
                lastChunkAt: Date.now() / 1000,
                usage,
                model: usage.model || latestStreamModel || '',
              });
            } else {
              // 200 OK without parseable usage -> mark existing cached RPC count stale so Python falls back cleanly
              markExistingUsageStale(req.status || 200);
            }
          } else {
            markExistingUsageStale(req.status || -1);
          }
        } catch {}
      });
      req.addEventListener('error', () => { markExistingUsageStale(-2); });
      origSend.call(req, lastHistoryReq.body);
    } catch {}
  };

  const origOpen = XMLHttpRequest.prototype.open;
  const origSetHeader = XMLHttpRequest.prototype.setRequestHeader;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(method, url) {
    try {
      this.__mcpTapMethod = String(method || 'POST');
      this.__mcpTapUrl = String(url || '');
      this.__mcpTapHeaders = {};
    } catch {}
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.setRequestHeader = function(k, v) {
    try {
      if (this.__mcpTapHeaders && k) this.__mcpTapHeaders[String(k)] = String(v);
    } catch {}
    return origSetHeader.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function(body) {
    try {
      if (!this.__mcpInternalRefresh && this.__mcpTapUrl && RPC_RE.test(this.__mcpTapUrl)) {
        const tapUrl = this.__mcpTapUrl;
        const rpcName = extractRpcName(tapUrl);
        const isHistory = HISTORY_RE.test(tapUrl);
        const isStream = STREAM_RE.test(tapUrl);
        const bodyStr = extractBodyStr(body);
        const reqBytes = bodyStr.length;
        absorbFreshHeaders(this.__mcpTapHeaders);
        if (isStream && bodyStr) publishStreamModelFromRequest(bodyStr);
        if (isHistory && bodyStr.length > 0 && bodyStr.length < 4096) {
          lastHistoryReq = {
            method: this.__mcpTapMethod || 'POST',
            url: tapUrl,
            headers: { ...(this.__mcpTapHeaders || {}) },
            body: bodyStr,
            withCredentials: !!this.withCredentials,
            appletId: currentAppletId(),
          };
        }
        let lastProgressEmit = 0;
        let lastProgressAt = 0;
        let lastProgressBytes = 0;
        let quiesceTimer = null;
        const streamStartMs = Date.now();
        const streamId = isStream ? (++nextStreamId) : 0;
        let capturedInResp = false;
        let capturedUsage = null;
        let doneEmitted = false;
        const finalizeXhr = (reason) => {
          try {
            if (doneEmitted) return;
            if (reason === 'xhr_event' && this.readyState !== 4) return;
            doneEmitted = true;
            if (quiesceTimer) { clearTimeout(quiesceTimer); quiesceTimer = null; }
            if (streamId) inflightStreams.delete(streamId);
            let status = Number(this.status || 0);
            if (status === 0 && (reason === 'quiescent' || reason === 'next_stream' || reason === 'dom_quiescent') && lastProgressBytes > 0) {
              status = 200;
            }
            let txt = '';
            try {
              if ((!this.responseType || this.responseType === 'text') && typeof this.responseText === 'string') {
                txt = this.responseText;
              }
            } catch {}
            if (txt) {
              const usage = parseUsageFromText(txt, tapUrl);
              if (usage) {
                capturedInResp = true;
                capturedUsage = usage;
                usage.stale = false;
                publishUsage(usage);
              }
            }
            if (isStream) {
              const endMs = (reason === 'quiescent' || reason === 'next_stream') && lastProgressAt > streamStartMs ? lastProgressAt : Date.now();
              const nowSec = endMs / 1000;
              const durMs = Math.max(0, endMs - streamStartMs);
              const tr = estimateThoughtReplyChars(txt);
              let retryAfter = null;
              try {
                const ra = this.getResponseHeader && this.getResponseHeader('retry-after');
                if (ra && !Number.isNaN(Number(ra))) retryAfter = Number(ra);
              } catch {}
              const qh = detectQuotaHint(status, status >= 400 ? txt : '');
              const byteLen = Math.max(txt.length, lastProgressBytes);
              if (status === 0) {
                publishNetSignal({ rpcMethod: rpcName, phase: 'network_failed', bytesReceived: txt.length, lastChunkAt: nowSec, requestSizeBytes: reqBytes, durationMs: durMs, streamId, errorMessage: 'XHR status 0 / network error' });
              } else if (status >= 400 || qh.quotaKind) {
                publishNetSignal({ rpcMethod: rpcName, phase: 'http_error', httpStatus: status || 429, retryAfterSec: retryAfter, quotaKind: qh.quotaKind, quotaDetail: qh.quotaDetail, bytesReceived: txt.length, lastChunkAt: nowSec, requestSizeBytes: reqBytes, durationMs: durMs, streamId, errorMessage: 'XHR HTTP ' + status });
              } else {
                publishNetSignal({ rpcMethod: rpcName, phase: 'completed', httpStatus: status, bytesReceived: byteLen, lastChunkAt: nowSec, streamCompletedAt: nowSec, requestSizeBytes: reqBytes, durationMs: durMs, thoughtChars: tr.thoughtChars, replyChars: tr.replyChars, usage: capturedUsage, model: (capturedUsage && capturedUsage.model) || latestStreamModel, streamId });
              }
              if (!capturedInResp) {
                setTimeout(refreshHistoryReadOnly, 800);
              }
            }
          } catch (err) {
            try {
              if (document.documentElement) {
                document.documentElement.dataset.mcpTapDebug = String(err && err.message ? err.message : err).slice(0, 200);
              }
            } catch {}
          }
        };
        const armQuiesce = () => {
          if (!isStream || doneEmitted) return;
          if (quiesceTimer) clearTimeout(quiesceTimer);
          quiesceTimer = setTimeout(() => {
            if (doneEmitted) return;
            // Never finalize an open readyState===3 stream during 15-45s Deep Think pauses;
            // open streams finalize on readyState===4, mcp-turn-quiescent, or next_stream.
            if (this.readyState === 4) {
              finalizeXhr('poll_ready4');
            }
          }, 4500);
        };
        if (isStream) {
          // R2-H11: Finalize any prior open StreamRunAgentTask that already received bytes before starting the next turn
          if (rpcName === 'StreamRunAgentTask') {
            for (const [prevId, meta] of Array.from(inflightStreams.entries())) {
              if (meta && meta.rpcMethod === 'StreamRunAgentTask' && typeof meta.finalizeIfReceived === 'function') {
                meta.finalizeIfReceived('next_stream');
              }
            }
          }
          inflightStreams.set(streamId, {
            rpcMethod: rpcName,
            startedAt: streamStartMs,
            finalizeIfReceived: (why) => { if (!doneEmitted && lastProgressBytes > 0) finalizeXhr(why); },
          });
          publishNetSignal({ rpcMethod: rpcName, phase: 'request_sent', lastChunkAt: streamStartMs / 1000, requestSizeBytes: reqBytes, streamId, model: latestStreamModel });
          this.addEventListener('progress', () => {
            try {
              const nowMs = Date.now();
              const sz = typeof this.responseText === 'string' ? this.responseText.length : 0;
              if (sz > lastProgressBytes) {
                lastProgressBytes = sz;
                lastProgressAt = nowMs;
              }
              armQuiesce();
              if (nowMs - lastProgressEmit < 500) return;
              lastProgressEmit = nowMs;
              publishNetSignal({ rpcMethod: rpcName, phase: 'streaming', httpStatus: this.status || 200, bytesReceived: sz, lastChunkAt: nowMs / 1000, requestSizeBytes: reqBytes, streamId });
            } catch {}
          });
        }
        const onDone = () => finalizeXhr('xhr_event');
        this.addEventListener('readystatechange', onDone);
        this.addEventListener('load', onDone);
        this.addEventListener('error', onDone);
        this.addEventListener('abort', onDone);
        this.addEventListener('loadend', onDone);
      }
    } catch {}
    return origSend.apply(this, arguments);
  };

  window.addEventListener('mcp-turn-quiescent', () => {
    try {
      for (const [, meta] of Array.from(inflightStreams.entries())) {
        if (meta && typeof meta.finalizeIfReceived === 'function') meta.finalizeIfReceived('dom_quiescent');
      }
    } catch {}
  });

  const origFetch = window.fetch;
  if (typeof origFetch === 'function') {
    window.fetch = function(input, init) {
      const reqUrl = extractUrlStr(input);
      const isStream = !!(reqUrl && STREAM_RE.test(reqUrl));
      const isHistory = !!(reqUrl && HISTORY_RE.test(reqUrl));
      const rpcName = extractRpcName(reqUrl);
      const bodyStr = extractBodyStr(init && init.body);
      const reqBytes = bodyStr.length;
      const streamStartMs = Date.now();
      const streamId = isStream ? (++nextStreamId) : 0;
      if (isStream) {
        inflightStreams.set(streamId, { rpcMethod: rpcName, startedAt: streamStartMs });
        publishNetSignal({ rpcMethod: rpcName, phase: 'request_sent', lastChunkAt: streamStartMs / 1000, requestSizeBytes: reqBytes, streamId, model: latestStreamModel });
      }
      const p = origFetch.apply(this, arguments);
      if (reqUrl && RPC_RE.test(reqUrl)) {
        if (init && init.headers) absorbFreshHeaders(init.headers);
        if (input && typeof input === 'object' && input.headers) absorbFreshHeaders(input.headers);
        if (isStream && bodyStr) publishStreamModelFromRequest(bodyStr);
        if (isHistory && bodyStr.length > 0 && bodyStr.length < 4096) {
          const hdrObj = {};
          try {
            const rawH = (init && init.headers) || (input && input.headers) || null;
            if (rawH) {
              const entries = (typeof Headers !== 'undefined' && rawH instanceof Headers)
                ? Array.from(rawH.entries())
                : (Array.isArray(rawH) ? rawH : Object.entries(rawH));
              for (const [k, v] of entries) hdrObj[String(k)] = String(v);
            }
          } catch {}
          lastHistoryReq = {
            method: (init && init.method) || (input && input.method) || 'POST',
            url: reqUrl,
            headers: hdrObj,
            body: bodyStr,
            withCredentials: !((init && init.credentials === 'omit') || (input && input.credentials === 'omit')),
            appletId: currentAppletId(),
          };
        }
        p.then((res) => {
          try {
            if (!res || typeof res.clone !== 'function') {
              if (streamId) inflightStreams.delete(streamId);
              return;
            }
            const status = Number(res.status || 0);
            let retryAfter = null;
            try {
              const ra = res.headers && res.headers.get && res.headers.get('retry-after');
              if (ra && !Number.isNaN(Number(ra))) retryAfter = Number(ra);
            } catch {}
            const cloned = res.clone();
            if (isStream && cloned.body && typeof cloned.body.getReader === 'function' && status >= 200 && status < 400) {
              const reader = cloned.body.getReader();
              const dec = new TextDecoder();
              let totalBytes = 0;
              let lastEmit = 0;
              let tailChunks = '';
              const pump = () => reader.read().then(({ done, value }) => {
                if (done) {
                  if (streamId) inflightStreams.delete(streamId);
                  tailChunks += dec.decode();
                  const nowSec = Date.now() / 1000;
                  const durMs = Math.max(0, Date.now() - streamStartMs);
                  const tr = estimateThoughtReplyChars(tailChunks);
                  const usage = parseUsageFromText(tailChunks, reqUrl);
                  if (usage) { usage.stale = false; publishUsage(usage); }
                  else { setTimeout(refreshHistoryReadOnly, 800); }
                  publishNetSignal({ rpcMethod: rpcName, phase: 'completed', httpStatus: status, bytesReceived: totalBytes, lastChunkAt: nowSec, streamCompletedAt: nowSec, requestSizeBytes: reqBytes, durationMs: durMs, thoughtChars: tr.thoughtChars, replyChars: tr.replyChars, usage, model: (usage && usage.model) || latestStreamModel, streamId });
                  return;
                }
                if (value) {
                  totalBytes += value.byteLength || value.length || 0;
                  tailChunks += dec.decode(value, { stream: true });
                  if (tailChunks.length > 1550000) tailChunks = tailChunks.slice(-1500000);
                  const nowMs = Date.now();
                  if (nowMs - lastEmit >= 500) {
                    lastEmit = nowMs;
                    publishNetSignal({ rpcMethod: rpcName, phase: 'streaming', httpStatus: status, bytesReceived: totalBytes, lastChunkAt: nowMs / 1000, requestSizeBytes: reqBytes });
                  }
                }
                return pump();
              }).catch((err) => {
                if (streamId) inflightStreams.delete(streamId);
                const nowSec = Date.now() / 1000;
                const isAbort = !!(err && (err.name === 'AbortError' || /abort/i.test(String(err.message || ''))));
                publishNetSignal({
                  rpcMethod: rpcName,
                  phase: isAbort ? 'idle' : 'network_failed',
                  httpStatus: status,
                  bytesReceived: totalBytes,
                  lastChunkAt: nowSec,
                  requestSizeBytes: reqBytes,
                  errorMessage: isAbort ? 'stream_aborted' : (err && err.message ? String(err.message) : 'stream_read_error'),
                });
              });
              pump();
              return;
            }
            cloned.text().then((txt) => {
              if (streamId) inflightStreams.delete(streamId);
              const nowSec = Date.now() / 1000;
              if (status >= 400) {
                const qh = detectQuotaHint(status, txt);
                if (isStream) {
                  publishNetSignal({ rpcMethod: rpcName, phase: 'http_error', httpStatus: status, retryAfterSec: retryAfter, quotaKind: qh.quotaKind, quotaDetail: qh.quotaDetail, bytesReceived: txt.length, lastChunkAt: nowSec, requestSizeBytes: reqBytes, errorMessage: 'fetch HTTP ' + status });
                }
                return;
              }
              const usage = parseUsageFromText(txt, reqUrl);
              if (usage) {
                usage.stale = false;
                publishUsage(usage);
              } else if (isStream) {
                setTimeout(refreshHistoryReadOnly, 800);
              }
              if (isStream) {
                const durMs = Math.max(0, Date.now() - streamStartMs);
                const tr = estimateThoughtReplyChars(txt);
                publishNetSignal({ rpcMethod: rpcName, phase: 'completed', httpStatus: status, bytesReceived: txt.length, lastChunkAt: nowSec, streamCompletedAt: nowSec, requestSizeBytes: reqBytes, durationMs: durMs, thoughtChars: tr.thoughtChars, replyChars: tr.replyChars, usage, model: (usage && usage.model) || latestStreamModel, streamId });
              }
            }).catch(() => { if (streamId) inflightStreams.delete(streamId); });
          } catch { if (streamId) inflightStreams.delete(streamId); }
        }).catch((err) => {
          if (streamId) inflightStreams.delete(streamId);
          if (isStream) {
            publishNetSignal({ rpcMethod: rpcName, phase: 'network_failed', lastChunkAt: Date.now() / 1000, requestSizeBytes: reqBytes, errorMessage: err && err.message ? String(err.message) : 'fetch_failed' });
          }
        });
      }
      return p;
    };
  }
})();
`;

  fs.writeFileSync(tapPath, TOKEN_TAP_MAIN_JS, 'utf8');
  execFileSync(process.execPath, ['--check', tapPath], { stdio: 'inherit' });
  console.log('Wrote & syntax-checked Patch 9 MAIN-world NetworkStreamTap + token tap:', tapPath);

  if (fs.existsSync(manifestPath)) {
    const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8').replace(/^\uFEFF/, ''));
    if (Array.isArray(manifest.content_scripts)) {
      const existingTap = manifest.content_scripts.find(
        (cs) => Array.isArray(cs.js) && cs.js.includes('content/token_tap_main.js')
      );
      if (!existingTap) {
        manifest.content_scripts.push({
          matches: ['*://*.aistudio.google.com/*', '*://*.gemini.google.com/*', '*://gemini.google.com/*'],
          js: ['content/token_tap_main.js'],
          run_at: 'document_start',
          world: 'MAIN',
        });
        fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + '\n', 'utf8');
        console.log('Patched manifest.json with MAIN-world NetworkStreamTap:', manifestPath);
      } else {
        let changed = false;
        if (Array.isArray(existingTap.matches)) {
          for (const pat of ['*://*.gemini.google.com/*', '*://gemini.google.com/*']) {
            if (!existingTap.matches.includes(pat)) {
              existingTap.matches.push(pat);
              changed = true;
            }
          }
        }
        if (changed) {
          fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + '\n', 'utf8');
          console.log('Updated manifest.json NetworkStreamTap matches with gemini.google.com:', manifestPath);
        } else {
          console.log('manifest.json already contains content/token_tap_main.js for AI Studio + Gemini');
        }
      }
    }
  }
}
