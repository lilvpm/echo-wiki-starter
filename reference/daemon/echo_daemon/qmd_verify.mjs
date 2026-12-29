// Independent expected-chunk and payload audit for the installed QMD 2.8.3 adapter.
import {readFileSync, writeFileSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {homedir} from 'node:os';
import {createRequire} from 'node:module';
import {pathToFileURL} from 'node:url';
const [base, action, directory, collection] = process.argv.slice(2);
const require = createRequire(base + '/package.json');
const YAML = require('yaml');
const hash = bytes => createHash('sha256').update(bytes).digest('hex');
const cache = process.env.XDG_CACHE_HOME || homedir() + '/.cache';
const model = cache + '/qmd/models/hf_ggml-org_embeddinggemma-300M-Q8_0.gguf';
const uri = 'hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf';
const configPath = (process.env.QMD_CONFIG_DIR || (process.env.XDG_CONFIG_HOME || homedir() + '/.config') + '/qmd') + '/index.yml';
const config = YAML.parse(readFileSync(configPath, 'utf8'));
if (config.models?.embed !== uri) throw Error('Unsupported embedding model; qualify adapter first');
const identity = {model: hash(readFileSync(model)), config: hash(readFileSync(configPath)),
  store: hash(readFileSync(base + '/dist/store.js')), llm: hash(readFileSync(base + '/dist/llm.js')),
  version: JSON.parse(readFileSync(base + '/package.json')).version, adapter: 1};
if (identity.version !== '2.8.3') throw Error('Unsupported QMD version; qualify adapter first');
if (action === 'identity') console.log(JSON.stringify(identity));
else if (action === 'prepare') {
  const original = config.collections?.[collection];
  if (!original || original.pattern !== '**/*.md' ||
      JSON.stringify([...(original.ignore || [])].sort()) !== JSON.stringify(['inbox.md','index.md','log.md']))
    throw Error('Unsupported collection selection; qualify adapter first');
  writeFileSync(directory + '/index.yml', YAML.stringify({...config,
    collections: {[collection]: {...original, path: directory + '/wiki'}}}));
  console.log(JSON.stringify({ok:true}));
} else if (action === 'verify') {
  const load = name => import(pathToFileURL(base + '/dist/' + name + '.js'));
  const {loadSqliteVec} = await load('db');
  const Database = require('better-sqlite3');
  const {LlamaCpp, setDefaultLlamaCpp} = await load('llm');
  const {chunkDocumentByTokens, getEmbeddingFingerprint} = await load('store');
  const db = new Database(directory + '/index.sqlite', {readonly:true});
  loadSqliteVec(db);
  const llm = new LlamaCpp({embedModel:model, inactivityTimeoutMs:0});
  try {
    const tokenizer = await llm.ensureEmbedModel();
    setDefaultLlamaCpp({tokenize:async s=>tokenizer.tokenize(s),detokenize:async t=>tokenizer.detokenize(t)});
    const expected = JSON.parse(readFileSync(directory + '/manifest.json'));
    const docs = db.prepare('select d.path,d.hash,c.doc from documents d join content c using(hash) where d.active=1 and d.collection=?').all(collection);
    let chunks = 0, missing = 0;
    const errors = [];
    if (JSON.stringify(docs.map(d=>d.path).sort()) !== JSON.stringify(Object.keys(expected).sort())) errors.push('document set mismatch');
    for (const d of docs) {
      if (hash(d.doc) !== expected[d.path] || d.hash !== hash(d.doc)) errors.push('body mismatch: ' + d.path);
      const wanted = await chunkDocumentByTokens(d.doc,undefined,undefined,undefined,d.path);
      chunks += wanted.length;
      const stored = db.prepare('select * from content_vectors where hash=? order by seq').all(d.hash);
      if (stored.length !== wanted.length) errors.push('chunk count: ' + d.path);
      for (let seq=0;seq<wanted.length;seq++) {
        const row = stored[seq];
        const payload = db.prepare('select embedding from vectors_vec where hash_seq=?').get(d.hash + '_' + seq);
        const bytes = payload?.embedding;
        const vector = bytes && Array.from({length:bytes.length/4}, (_,i)=>bytes.readFloatLE(i*4));
        if (!row || row.seq !== seq || row.pos !== wanted[seq].pos || row.total_chunks !== wanted.length ||
            row.model !== uri || row.embed_fingerprint !== getEmbeddingFingerprint(uri) ||
            !vector || vector.length !== 768 || !vector.every(Number.isFinite) || !vector.some(x=>x!==0)) missing++;
      }
    }
    console.log(JSON.stringify({ok:missing===0 && errors.length===0, documents:docs.length, chunks, missing, errors}));
  } finally { db.close(); await llm.dispose(); }
} else throw Error('Unknown operation');
