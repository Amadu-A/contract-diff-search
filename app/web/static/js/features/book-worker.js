// app/web/static/js/features/book-worker.js
/** Только локальный предпросмотр. Сравнение и повторная проверка формата выполняются на сервере. */
const MB = 1024 ** 2;
const decoder = new TextDecoder('utf-8', { fatal: true });
function check(value) {
  if (!value) throw new Error('Предпросмотр книги ограничен. Можно запустить серверную проверку.');
}

/** Центральный каталог ZIP, без ZIP64, шифрования, внешних ресурсов и извлечения файлов. */
async function archive(file) {
  check(file.size <= 32 * MB);
  const buffer = await file.arrayBuffer();
  const data = new DataView(buffer);
  const u16 = i => data.getUint16(i, true);
  const u32 = i => data.getUint32(i, true);
  let p = file.size - 22;
  while (p >= Math.max(0, file.size - 65557) && u32(p) !== 0x06054b50) p--;
  check(p >= 0 && u32(p) === 0x06054b50);
  const count = u16(p + 10);
  check(count <= 4000);
  p = u32(p + 16);
  const entries = new Map();
  let total = 0;
  for (let i = 0; i < count; i++) {
    check(u32(p) === 0x02014b50 && !(u16(p + 8) & 1));
    const method = u16(p + 10), compressed = u32(p + 20), size = u32(p + 24);
    const length = u16(p + 28), name = decoder.decode(new Uint8Array(buffer, p + 46, length));
    total += size;
    check(!entries.has(name) && !name.split('/').includes('..') && !/[:\\]/.test(name) &&
      total <= 64 * MB && size <= 10 * MB && size <= 500 * compressed && [0, 8].includes(method));
    entries.set(name, { method, compressed, size, offset: u32(p + 42) });
    p += 46 + length + u16(p + 30) + u16(p + 32);
  }
  let remaining = 80 * MB;
  return async function read(name, binary = false) {
    check(entries.has(name));
    const { method, compressed, size, offset } = entries.get(name);
    remaining -= size;
    check(remaining >= 0 && u32(offset) === 0x04034b50);
    const start = offset + 30 + u16(offset + 26) + u16(offset + 28);
    check(start + compressed <= file.size);
    let stream = file.slice(start, start + compressed).stream();
    if (method) stream = stream.pipeThrough(new DecompressionStream('deflate-raw'));
    const bytes = new Uint8Array(size);
    const reader = stream.getReader();
    let used = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      check(used + value.length <= size);
      bytes.set(value, used);
      used += value.length;
    }
    check(used === size);
    if (binary) return bytes;
    const xml = decoder.decode(bytes);
    check(!/<!DOCTYPE|<!ENTITY/i.test(xml));
    return xml;
  };
}

function decode(text) {
  return text.replace(/&(amp|quot|apos|lt|gt|#x[\da-f]+|#\d+);/gi, (_, k) =>
    k.startsWith('#') ? String.fromCodePoint(k[1] === 'x' ? parseInt(k.slice(2), 16) : Number(k.slice(1))) :
      ({amp:'&',lt:'<',gt:'>',quot:'"',apos:"'"})[k]);
}

/** Ограниченный разбор нужных элементов OOXML. Нет DOM, выполнения формул и сетевого доступа. */
function* nodes(xml, tag) {
  const pattern = new RegExp('<(?:[\\w-]+:)?'+tag+'(?=[\\s/>])([^<>]*?)(?:/>|>([\\s\\S]*?)</(?:[\\w-]+:)?'+tag+'>)', 'g');
  for (const match of xml.matchAll(pattern)) {
    const attributes = Object.create(null);
    for (const [, key,, val] of match[1].matchAll(/([\w:.-]+)\s*=\s*(["'])(.*?)\2/g)) {
      attributes[key.split(':').pop()] = decode(val);
    }
    yield { ...attributes, content:match[2] || '' };
  }
}
const first = (xml, tag) => nodes(xml, tag).next().value;
const textOf = xml => [...nodes(xml, 't')].map(t => decode(t.content)).join('');
function coords(address) {
  const [, letters, row] = /^([A-Z]+)(\d+)$/.exec(address);
  const col = [...letters].reduce((n, c) => n * 26 + c.charCodeAt(0) - 64, 0);
  check(+row >= 1 && +row <= 1048576 && col <= 16384);
  return [+row, col];
}
async function relations(read, path) {
  const dir = path.slice(0, path.lastIndexOf('/') + 1);
  const xml = await read(dir + '_rels/' + path.slice(dir.length) + '.rels');
  const links = new Map();
  for (const rel of nodes(xml, 'Relationship')) {
    if (rel.TargetMode === 'External') continue;
    const target = new URL(rel.Target, 'https://local.invalid/' + path);
    check(target.host === 'local.invalid');
    const name = decodeURIComponent(target.pathname.slice(1));
    links.set(rel.Id, name);
    links.set(rel.Type.split('/').pop(), name);
  }
  return links;
}

/** Проверяет размер растра по заголовку до передачи изображения декодеру браузера. */
function pixels(bytes) {
  const data = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (data.getUint32(0) === 0x89504e47 && data.getUint32(12) === 0x49484452) {
    return data.getUint32(16) * data.getUint32(20);
  }
  if (data.getUint32(0) === 0x47494638) return data.getUint16(6,true) * data.getUint16(8,true);
  check(data.getUint16(0) === 0xffd8);
  for (let p = 2; p < bytes.length;) {
    check(bytes[p++] === 0xff);
    while (bytes[p] === 0xff) p++;
    const tag = bytes[p++], length = data.getUint16(p);
    check(length >= 2 && p + length <= bytes.length && tag !== 0xda);
    if (tag >= 0xc0 && tag <= 0xcf && ![0xc4,0xc8,0xcc].includes(tag)) {
      check(length >= 8);
      return data.getUint16(p+3) * data.getUint16(p+5);
    }
    p += length;
  }
  return 0;
}

async function drawings(read, path, budget) {
  const links = await relations(read, path);
  const xml = await read(links.get('drawing'));
  if (!first(xml,'blip')) return [];
  const images = await relations(read, links.get('drawing'));
  const pictures = [];
  for (const type of ['twoCellAnchor','oneCellAnchor']) {
    for (const {content} of nodes(xml, type)) {
      const name = images.get(first(content,'blip')?.embed);
      if (!name || !/\.(png|jpe?g|gif)$/i.test(name)) continue;
      check(--budget.images >= 0);
      const bytes = await read(name, true);
      const area = pixels(bytes);
      budget.pixels -= area;
      check(area > 0 && budget.pixels >= 0);
      const mime = 'image/'+name.split('.').pop().toLowerCase().replace(/^jpg$/, 'jpeg');
      const reader = new FileReaderSync();
      const pic = {src:reader.readAsDataURL(new Blob([bytes], {type:mime}))};
      for (const tag of ['from','to']) {
        const part = first(content,tag)?.content;
        if (part) pic[tag] = ['row','col','rowOff','colOff'].map((k,i) => {
          const n = Number(first(part,k)?.content || 0);
          return i<2 ? n+1 : n/9525;
        });
      }
      const ext = first(content, 'ext');
      pic.width = Number(ext?.cx || 0)/9525;
      pic.height = Number(ext?.cy || 0)/9525;
      if (pic.from) pictures.push(pic);
    }
  }
  return pictures;
}

async function preview(file) {
  const read = await archive(file);
  const path = (await relations(read, '')).get('officeDocument');
  const links = await relations(read, path);
  const strings = [], styles = [];
  if (links.has('sharedStrings')) {
    for (const {content} of nodes(await read(links.get('sharedStrings')), 'si')) {
      check(strings.length < 100000);
      strings.push(textOf(content));
    }
  }
  if (links.has('styles')) {
    const xml = await read(links.get('styles'));
    const fonts = [...nodes(xml, 'font')];
    const fills = [...nodes(xml, 'fill')];
    for (const xf of nodes(first(xml, 'cellXfs')?.content || '', 'xf')) {
      const align = first(xf.content, 'alignment');
      styles.push({bold:!!first(fonts[xf.fontId]?.content || '', 'b'),align:align?.horizontal,
        fill:first(fills[xf.fillId]?.content || '','fgColor')?.rgb?.slice(-6)});
    }
  }
  const sheets = [];
  const budget = {images: 24, pixels: 48000000, dimensions: 200000};
  let cellsLeft = 80000, charsLeft = 4000000;
  for (const info of nodes(await read(path),'sheet')) {
    check(sheets.length < 128);
    const part = links.get(info.id), xml = await read(part);
    const sheet = {name:info.name,id:'local'+sheets.length,state:info.state || 'visible',cells:[],merges:[],
      rows:{},columnRanges:[],maxRow:1,maxCol:1,pictures:[]};
    for (const col of nodes(xml,'col')) {
      check(--budget.dimensions >= 0 && +col.min>=1 && +col.max<=16384 && +col.min<=+col.max);
      sheet.columnRanges.push({start:+col.min,end:+col.max,width:+col.width,hidden:col.hidden==='1'});
    }
    sheet.columnRanges.sort((a,b)=>a.start-b.start);
    check(sheet.columnRanges.every((col,i,list)=>i===0 || list[i-1].end < col.start));
    for (const m of nodes(xml,'mergeCell')) {
      check(sheet.merges.length<5000);
      sheet.merges.push(m.ref.split(':').flatMap(coords));
    }
    for (const row of nodes(xml,'row')) {
      if (row.ht || row.hidden) {
        check(--budget.dimensions >= 0 && +row.r >= 1 && +row.r <= 1048576);
        sheet.rows[row.r]={height:+row.ht,hidden:row.hidden==='1'};
      }
      for (const cell of nodes(row.content,'c')) {
        check(--cellsLeft>=0);
        const [r,c] = coords(cell.r);
        const raw = decode(first(cell.content,'v')?.content || '');
        const formula = decode(first(cell.content,'f')?.content || '');
        const display = cell.t==='s' ? strings[+raw] : cell.t==='inlineStr' ? textOf(cell.content) :
          cell.t==='b' ? (+raw ? 'TRUE':'FALSE') : raw;
        if (!display && !formula) continue;
        const value = formula ? '='+formula : display;
        charsLeft-=value.length+display.length;
        check(charsLeft>=0);
        sheet.maxRow=Math.max(sheet.maxRow,r);
        sheet.maxCol=Math.max(sheet.maxCol,c);
        sheet.cells.push({row:r,col:c,value,display:display || value,address:cell.r,style:styles[cell.s]});
      }
    }
    if (first(xml,'drawing')) sheet.pictures=await drawings(read,part,budget);
    sheets.push(sheet);
  }
  check(sheets.length);
  return sheets;
}

self.onmessage = async ({data}) => {
  try { self.postMessage({sheets:await preview(data)}); }
  catch { self.postMessage({error:'Предпросмотр недоступен. Запустите сравнение для проверки файла на сервере.'}); }
};
