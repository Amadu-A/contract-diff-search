// app/web/static/js/features/books.js
/** Жизненный цикл предпросмотра, фильтров и навигации по фактам Excel. */
import { apiRequest,jobUrl } from '../api.js';
import { Grid } from './grid.js';

const root = document.querySelector('[data-books]');
const get = key => root.querySelector('[data-'+key+']');
const format = number => number.toLocaleString('ru-RU');
const kinds = {changed:'Изменено',added:'Добавлено',removed:'Удалено'};
const pageSize = 60;

export function element(tag, text, className='') {
  const node=document.createElement(tag);
  node.className=className;
  node.textContent=text;
  return node;
}

export class Workbooks {
  constructor(showError) {
    this.error = error => { if (error.name!=='AbortError') showError(error); };
    this.grids = [...root.querySelectorAll('[data-book]')].map(view => new Grid(view,this));
    this.filters=root.querySelector('.book-list__filters');
    this.list=get('book-items');
    this.pager=root.querySelector('.book-list footer');
    this.sheet=get('book-sheet');
    this.kind=get('book-kind');
    this.query=get('book-query');
    this.sheet.onchange=() => {
      this.setKinds();
      if (this.sheet.value) this.grids.forEach(grid => grid.open(this.sheet.value));
      this.filter();
    };
    this.kind.onchange=() => this.filter();
    this.query.oninput=() => {
      clearTimeout(this.timer);
      this.timer=setTimeout(() => this.filter(),180);
    };
    get('book-prev').onclick=() => this.select(this.position-1).catch(this.error);
    get('book-next').onclick=() => this.select(this.position+1).catch(this.error);
    get('book-sync').onclick=() => {
      this.sync=!this.sync;
      get('book-sync').setAttribute('aria-pressed',String(this.sync));
      if (this.sync) this.grids[0].synchronize();
    };
    this.clear();
  }

  clear() {
    this.controller?.abort();
    this.listController?.abort();
    this.controller=new AbortController();
    clearTimeout(this.timer);
    this.job=null;
    this.summary=null;
    this.sequence=0;
    this.sync=true;
    get('book-sync').setAttribute('aria-pressed','true');
    this.grids.forEach(grid => grid.clear());
    this.filters.hidden=this.pager.hidden=true;
    this.sheet.replaceChildren();
    this.kind.replaceChildren();
    this.query.value='';
    this.list.replaceChildren(element('p','Здесь появятся различия\nпосле сравнения документов'));
    get('book-total').textContent='0';
    get('book-stats').replaceChildren();
    get('notes-error').hidden=true;
    for (const key of ['notes','book-report']) {
      get(key).removeAttribute('href');
      get(key).setAttribute('aria-disabled','true');
    }
    get('cell-dialog').close();
    get('cell-dialog').querySelector('pre').textContent='';
    this.page=[];
    this.position=-1;
    this.total=0;
  }

  load(files) {
    get('book-stats').replaceChildren(element('strong',files.every(Boolean)?'Файлы готовы к сравнению':'Выберите две книги'),
      element('span','Excel · XLSX'),element('span','Сравнение значений ячеек'));
    files.forEach((file,i)=>{ if (file) this.grids[i].local(file); });
  }

  async result(job,summary) {
    this.job=job;
    this.summary=summary;
    const s=summary.statistics;
    const stats=get('book-stats');
    stats.replaceChildren(element('strong','Сравнение завершено'));
    for (const [label,value] of [['Листов с отличиями',s.affected+' из '+s.sheets],...Object.entries(kinds).map(([k,v])=>[v,format(s[k])])]) {
      const item=element('span',label+' ');
      item.append(element('b',value));
      stats.append(item);
    }
    get('book-total').textContent=format(s.total);
    for (const [key,path] of [['book-report','/report'],['notes','/export/new?format=xlsx']]) {
      if (key==='notes' && !summary.exports.xlsx.available) {
        get('notes-error').hidden=false;
        get('notes-error').textContent=summary.exports.xlsx.reason;
        continue;
      }
      get(key).href=jobUrl(job,path);
      get(key).removeAttribute('aria-disabled');
    }
    this.sheet.add(new Option('Все листы',''));
    for (const m of summary.sheets) this.sheet.add(new Option(m.name+(m.action?' · '+kinds[m.action]:''),m.id));
    this.filters.hidden=this.pager.hidden=false;
    this.setKinds();
    for (const grid of this.grids) grid.ready(summary);
    await this.select(0,true);
  }

  request(path,params,signal=this.controller.signal) {
    return apiRequest(jobUrl(this.job,path+'?'+new URLSearchParams(params)),{signal});
  }

  setKinds() {
    const counts=this.summary.sheets.find(s => s.id===this.sheet.value)?.counts || this.summary.statistics;
    this.kind.replaceChildren(new Option('Все изменения · '+format(counts.total),''));
    for (const [key,label] of Object.entries(kinds)) this.kind.add(new Option(label+' · '+format(counts[key]),key));
  }

  filter() {
    this.select(0,true).catch(this.error);
  }

  async select(position,reload=false) {
    const sequence=++this.sequence,controller=this.controller;
    const offset=Math.floor(position/pageSize)*pageSize;
    if (reload || this.offset!==offset) {
      this.listController?.abort();
      this.listController=new AbortController();
      const page=await this.request('/differences',{sheet_id:this.sheet.value,kind:this.kind.value,q:this.query.value,offset,limit:pageSize},this.listController.signal);
      if (controller.signal.aborted || this.sequence!==sequence) return;
      this.total=page.total;
      this.page=page.items;
      this.offset=offset;
      this.list.replaceChildren();
      if (!this.total) this.list.append(element('p','В выборке нет различий'));
      this.page.forEach((item,index) => {
        const node=element('button','');
        node.dataset.item=item.id;
        const addresses=(item.old?.address || '—')+' → '+(item.new?.address || '—');
        const label=item.label || item.new?.value || item.old?.value || item.reasons.join(', ');
        node.append(element('small',(this.sheet.value?'':item.sheet_name+' · ')+addresses),element('strong',label));
        const values=element('span','');
        values.append(element('span',item.old?.value??'Нет значения'), ' → ',element('span',item.new?.value??'Нет значения'));
        node.append(values);
        node.title=[item.sheet_name,addresses,kinds[item.kind],...item.reasons,item.old?.value,item.new?.value].join('\n');
        node.setAttribute('aria-label',node.title);
        node.onclick=()=>this.select(offset+index).catch(this.error);
        this.list.append(node);
      });
    }
    const item=this.page[position-offset];
    this.position=position;
    get('book-position').textContent=(item?position+1:0)+' из '+format(this.total);
    get('book-prev').disabled=!position;
    get('book-next').disabled=position+1>=this.total;
    for (const node of this.list.querySelectorAll('button')) node.setAttribute('aria-current',String(node.dataset.item===item?.id));
    const active=this.list.querySelector('[aria-current=true]');
    if (active) {
      const bounds=active.getBoundingClientRect(), parent=this.list.getBoundingClientRect();
      if (bounds.bottom>parent.bottom || bounds.top<parent.top) this.list.scrollTop+=bounds.top-parent.top;
    }
    if (!item) {
      this.grids.forEach(grid=>grid.open(this.sheet.value || this.summary.sheets[0].id));
      return;
    }
    this.go(item);
  }

  go(item) {
    for (const grid of this.grids) {
      const cell=item[grid.side],other=item[grid.side==='old'?'new':'old'];
      if (cell || this.sync) grid.open(item.sheet_id,cell || null,item.insertion || other);
    }
  }

  changeTab(grid,id) {
    grid.open(id);
    if (!this.sync) return;
    const other=this.grids.find(g=>g!==grid);
    const sheet=other.sheets.find(s=>s.name===grid.current?.name);
    if (sheet) other.open(sheet.id);
  }
}
