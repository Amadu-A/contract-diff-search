// app/web/static/js/features/grid.js
/** Двумерное окно с раздельными логическими координатами прокрутки и геометрией ячеек. */
import { element } from './books.js';

const rowStep=20,colStep=88;
const markers={changed:'Изменено',added:'Добавлено',removed:'Удалено'};
function letter(n) {
  let s='';
  while(n>0) { n--; s=String.fromCharCode(65+n%26)+s; n=Math.floor(n/26); }
  return s;
}

function place(node,x,y,w,h) {
  Object.assign(node.style,{left:x+'px',top:y+'px',width:w+'px',height:h+'px'});
  return node;
}

function mapped(mapping,n) {
  const values=Object.entries(mapping).filter(([,v])=>v.target);
  if (!values.length) return n;
  const [i,v]=values.reduce((best,p)=>Math.abs(+p[0]-n)<Math.abs(+best[0]-n)?p:best);
  return Math.max(1,v.target+n-i);
}

function fullText(cell) {
  if (!cell) return 'Значение отсутствует';
  const cache=cell.formula ? '\nСохранённый результат — '+(cell.cache ?? 'нет данных') : '';
  return cell.value+cache;
}

export class Grid {
  constructor(view,owner) {
    this.view=view;
    this.owner=owner;
    this.side=view.dataset.book;
    this.get=key=>view.querySelector('[data-'+key+']');
    this.scroll=view.querySelector('.book__scroll');
    this.size=view.querySelector('.book__size');
    this.window=view.querySelector('.book__window');
    this.tabs=this.get('tabs');
    this.picker=this.get('sheet-picker');
    this.search=view.querySelector('.book__search');
    this.input=this.search.querySelector('input');
    this.get('find').onclick=()=>{
      this.search.hidden=!this.search.hidden;
      if (!this.search.hidden) this.input.focus();
      this.schedule();
    };
    this.search.querySelector('button').onclick=()=>this.find().catch(owner.error);
    this.input.onkeydown=e=>{ if(e.key==='Enter') this.find().catch(owner.error); };
    this.input.oninput=()=>{ this.hit=0; };
    this.get('left').onclick=()=>this.tabs.scrollBy({left:-220});
    this.get('right').onclick=()=>this.tabs.scrollBy({left:220});
    this.picker.onchange=()=>owner.changeTab(this,this.picker.value);
    const scale=this.get('scale');
    scale.onchange=()=>this.schedule();
    for (const [key,delta] of [['more',1],['less',-1]]) {
      this.get(key).onclick=()=>{
        scale.selectedIndex=Math.min(scale.length-1,Math.max(0,scale.selectedIndex+delta));
        this.schedule();
      };
    }
    for (const k of ['address','value']) this.get(k).onclick=()=>{
      const dialog=document.querySelector('[data-cell-dialog]');
      dialog.querySelector('h2').textContent=this.current.name+' · '+this.get('address').textContent;
      dialog.querySelector('pre').textContent=this.get('value').textContent;
      dialog.showModal();
    };
    this.scroll.onscroll=()=>{
      const muted=this.ignore===this.scroll.scrollTop+':'+this.scroll.scrollLeft;
      this.ignore=null;
      this.schedule(!muted);
    };
    this.cache=new Map();
    new ResizeObserver(()=>this.schedule()).observe(this.scroll);
  }

  clear() {
    this.worker?.terminate();
    this.worker=null;
    clearTimeout(this.timeout);
    this.abort?.abort();
    this.cache.clear();
    cancelAnimationFrame(this.frame);
    this.current=null;
    this.absent=true;
    this.input.value='';
    this.size.removeAttribute('style');
    this.sheets=[];
    this.window.replaceChildren();
    this.tabs.replaceChildren();
    this.picker.replaceChildren();
    this.get('book-name').textContent='';
    this.get('book-count').textContent='';
    this.get('scale').value='100';
    this.get('book-mode').hidden=true;
    this.search.hidden=true;
    this.data=null;
    this.info();
    this.notice('Документ не загружен');
  }

  notice(text) {
    this.window.replaceChildren(element('p',text,'book__notice'));
  }

  local(file) {
    this.get('book-name').textContent=file.name;
    this.notice('Чтение книги…');
    const worker=this.worker=new Worker(new URL('./book-worker.js',import.meta.url),{type:'module'});
    const finish=data=>{
      worker.terminate();
      if (this.worker!==worker) return;
      clearTimeout(this.timeout);
      this.worker=null;
      if (!data?.sheets) this.notice(data?.error || 'Предпросмотр недоступен. Можно запустить сравнение.');
      else this.setSheets(data.sheets);
    };
    worker.onmessage=e=>finish(e.data);
    worker.onerror=()=>finish();
    this.timeout=setTimeout(()=>finish(),15000);
    worker.postMessage(file);
  }

  ready(summary) {
    this.get('book-name').textContent=summary.documents[this.side].name;
    this.setSheets(summary.sheets);
  }

  setSheets(sheets) {
    this.sheets=sheets;
    this.get('book-count').textContent=sheets.filter(s=>!this.owner.job || s[this.side]).length+' листов';
    for (const s of sheets) {
      const state=(this.owner.job?s[this.side]:s)?.state;
      const title=s.name+(state && state!=='visible'?' · скрыт ('+state+')':'')+(s.action?' · '+markers[s.action]:'');
      const button=element('button',title);
      button.title=title;
      button.dataset.tab=s.id;
      if (s.counts?.total) button.append(element('small',s.counts.total));
      button.onclick=()=>this.owner.changeTab(this,s.id);
      this.tabs.append(button);
      this.picker.add(new Option(title,s.id));
    }
    this.open(sheets[0].id);
  }

  info(cell,absent=false) {
    this.active=cell;
    this.missing=absent;
    this.get('address').textContent=cell?.address || (absent?'—':'');
    this.get('value').textContent=cell || absent ? fullText(cell):'';
    for(const node of [this.get('address'),this.get('value'),this.view.querySelector('em')]) node.hidden=!cell && !absent;
  }

  open(id,cell,other) {
    const sheet=this.sheets.find(s=>s.id===id);
    if(!sheet) return;
    this.abort?.abort();
    this.current=sheet;
    this.data=null;
    this.info(cell,cell===null);
    this.hit=0;
    this.input.value='';
    this.search.querySelector('small').textContent='';
    this.picker.value=id;
    for(const button of this.tabs.children) {
      button.setAttribute('aria-current',String(button.dataset.tab===id));
      if(button.dataset.tab===id) {
        const rect=button.getBoundingClientRect(),box=this.tabs.getBoundingClientRect();
        if(rect.x<box.x || rect.right>box.right) this.tabs.scrollLeft+=rect.x-box.x;
      }
    }
    this.get('book-mode').hidden=sheet.mode!=='coordinate';
    this.get('book-mode').textContent='Сравнение по адресам ячеек';
    const meta=this.owner.job?sheet[this.side]:sheet;
    this.absent=!meta;
    if(!meta) {
      this.notice('В этой редакции лист отсутствует');
      return;
    }
    this.rows=Math.max(50,meta.maxRow || meta.rows);
    this.cols=Math.max(14,meta.maxCol || meta.columns);
    this.size.style.height=(this.rows*rowStep+this.scroll.clientHeight)+'px';
    this.size.style.width=(this.cols*colStep+this.scroll.clientWidth)+'px';
    const target=cell || other;
    this.insertionRow=Math.min(this.rows,target?.row || 1);
    this.move(target?.row || 1,target?.col || 1);
  }

  move(row,col) {
    const targetRow=Math.max(1,Math.min(row,this.rows));
    const targetCol=Math.max(1,Math.min(col,this.cols));
    this.scroll.scrollTop=(targetRow-1)*rowStep;
    this.scroll.scrollLeft=(targetCol-1)*colStep;
    this.ignore=this.scroll.scrollTop+':'+this.scroll.scrollLeft;
    this.schedule();
  }

  schedule(sync=false) {
    cancelAnimationFrame(this.frame);
    this.frame=requestAnimationFrame(()=>{
      if (!this.current || this.absent) return;
      this.render(sync).catch(this.owner.error);
    });
  }

  synchronize() {
    if(!this.owner.sync || !this.current || !this.data) return;
    const other=this.owner.grids.find(g=>g!==this);
    if(other.current?.name!==this.current.name) {
      const sheet=other.sheets.find(s=>s.name===this.current.name);
      if(sheet) other.open(sheet.id);
    }
    if(!other.absent && other.current?.name===this.current.name) other.move(mapped(this.data.rows,this.row),mapped(this.data.columns,this.col));
  }

  async find() {
    const q=this.input.value;
    if(!q || !this.current || this.absent) return;
    const sheet=this.current;
    const index=this.hit;
    let items,total;
    if(this.owner.job) {
      const response=await this.owner.request('/search/'+this.side,{sheet_id:sheet.id,q,offset:index,limit:1});
      items=response.items;
      total=response.total;
    } else {
      items=sheet.cells.filter(c=>(c.address+' '+c.value).toLowerCase().includes(q.toLowerCase()));
      total=items.length;
      items=items.slice(index);
    }
    if (sheet!==this.current || this.input.value!==q) return;
    this.search.querySelector('small').textContent=total?(index+1)+' из '+total:'Не найдено';
    if (total && items.length) {
      this.hit=(index+1)%total;
      this.info(items[0]);
      this.move(items[0].row,items[0].col);
      this.schedule(true);
    }
  }

  async render(sync) {
    const sheet=this.current;
    this.row=1+Math.min(this.rows-1,Math.round(this.scroll.scrollTop/rowStep));
    this.col=1+Math.min(this.cols-1,Math.round(this.scroll.scrollLeft/colStep));
    const r=Math.max(1,Math.floor((this.row-1)/40)*40-39);
    const c=Math.max(1,Math.floor((this.col-1)/16)*16-15);
    const key=sheet.id+':'+r+':'+c;
    this.abort?.abort();
    const controller=this.abort=new AbortController();
    let data=this.cache.get(key);
    if(!data) {
      if (this.owner.job) {
        data=await this.owner.request('/preview/'+this.side,{sheet_id:sheet.id,row_start:r,col_start:c,
          row_count:Math.min(160,1048577-r),col_count:Math.min(64,16385-c)},controller.signal);
      } else {
        const merges=sheet.merges.filter(([y,x,b,d])=>y<r+160 && x<c+64 && b>=r && d>=c);
        const anchors=new Set(merges.map(([y,x])=>y+':'+x));
        const columns={};
        for (const range of sheet.columnRanges) {
          if (range.start>=c+64) break;
          for (let i=Math.max(range.start,c);i<=range.end && i<c+64;i++) columns[i]=range;
        }
        data={...sheet,merges,columns,cells:sheet.cells.filter(a=>a.row>=r && a.row<r+160 && a.col>=c && a.col<c+64 || anchors.has(a.row+':'+a.col))};
      }
      if(controller.signal.aborted) return;
      if(this.cache.size>=4) this.cache.delete(this.cache.keys().next().value);
      this.cache.set(key,data);
    }
    this.data=data;
    this.draw(data);
    if(sync) this.synchronize();
  }

  /** Считает координаты относительно текущего логического якоря, независимо от размеров другой книги. */
  draw(data) {
    const zoom=Number(this.get('scale').value)/100;
    const width=this.scroll.clientWidth,height=this.scroll.clientHeight;
    this.window.style.width=width+'px';
    this.window.style.height=height+'px';
    if(!width || !height) return;
    const hasImages=!!data.pictures.length;
    const sizes=new Map();
    const merged=new Map(data.merges.map(m=>[m[0]+':'+m[1],m]));
    const stretches=new Map();
    for (const a of data.cells) {
      if(merged.has(a.row+':'+a.col)) continue;
      if(!stretches.has(a.col)) stretches.set(a.col,[]);
      stretches.get(a.col).push(a.display.length);
    }
    const compact=new Set();
    for(const [col,lengths] of stretches) {
      lengths.sort((a,b)=>a-b);
      if(lengths[Math.floor(lengths.length*.5)]<=15) compact.add(col);
    }
    const pictureEnd=Math.max(0,...data.pictures.map(p=>p.to?.[1] || 0));
    const fitEnd=Math.min(64,Math.max(pictureEnd,...data.merges.map(m=>m[3])));
    let pageWidth=0;
    for(let i=1;i<=fitEnd;i++) pageWidth+=Math.max(20,(data.columns[i]?.width || 10)*7);
    const fit=Math.max(.4,Math.min(1,(width-44)/Math.max(1,pageWidth)));
    const column=i=>{
      const w=data.columns[i]?.width || 10;
      return Math.round(zoom*(hasImages?Math.max(20,w*7)*fit:Math.max(59,Math.min(compact.has(i)?96:385,w*7+6))));
    };
    const cells=new Map();
    for(const a of data.cells) {
      const key=a.row+':'+a.col;
      cells.set(key,a);
      if(hasImages || merged.has(key)) continue;
      const count=a.display.split('\n').reduce((n,s)=>n+Math.max(1,Math.ceil(s.length*6.8*zoom/Math.max(1,column(a.col)-14))),0);
      sizes.set(a.row,Math.max(sizes.get(a.row)||0,Math.min(165,15+17*count)));
    }
    const row=i=>Math.round(zoom*(hasImages ? Math.max(16,Math.min(95,(data.rows[i]?.height || 15)*fit*4/3)) :
      Math.max(sizes.get(i)||0,48,Math.min(360,(data.rows[i]?.height || 15)*4/3))));
    function axis(anchor,size,extent,head,maximum,margin) {
      let start=anchor,corner=head;
      while(start>1 && corner>head-margin) corner-=size(--start);
      corner=Math.min(head+margin,head*2-corner);
      let offset=corner;
      for(let n=anchor-1;n>=start;n--) offset-=size(n);
      const points=new Map();
      for(let n=start;offset<extent && n<=maximum;n++) {
        points.set(n,offset);
        offset+=size(n);
      }
      function at(n) {
        if(points.has(n)) return points.get(n);
        if(n<start) {
          let p=points.get(start) ?? head;
          for(let k=start-1;k>=n && p>-extent*2;k--) p-=size(k);
          return p;
        }
        let p=offset;
        for(let k=start+points.size;k<n && p<extent*3;k++) p+=size(k);
        return p;
      }
      return {points,at};
    }
    const margin=Math.min(440,Math.max(0,width-column(this.col)-48));
    const x=axis(this.col,column,width,42,16384,margin);
    const y=axis(this.row,row,height,30,1048576,this.row===1?0:Math.min(height*.43,height-row(this.row)-35));
    const fragment=document.createDocumentFragment();
    const draw=(node,left,top,w,h)=>fragment.append(place(node,left,top,w,h));
    const covered=new Set();
    const cell=(r,c,left,top,w,h,merge=false)=>{
      const a=cells.get(r+':'+c);
      const node=element(a?'button':'div',a?.display || '','book__cell');
      if(a) {
        node.dataset.cell=a.address;
        node.dataset.kind=a.kind || '';
        node.title=[a.address,markers[a.kind],fullText(a)].filter(Boolean).join('\n');
        node.setAttribute('aria-label',node.title);
        const style=a.style || {};
        node.style.fontSize=Math.max(8,zoom*Math.min(17,(style.size || 10)*1.15))+'px';
        if(style.bold) node.style.fontWeight='bold';
        if(/^[a-f\d]{6}$/i.test(style.fill)) node.style.backgroundColor='#'+style.fill;
        node.style.textAlign=['left','center','right'].includes(style.align)?style.align:'left';
        node.classList.toggle('is-active',this.active?.address===a.address);
        node.onclick=async()=>{
          this.info(a);
          if(a.difference_id) {
            const index=this.owner.page.findIndex(item=>item.id===a.difference_id);
            if(index>=0) this.owner.select(this.owner.offset+index).catch(this.owner.error);
            else {
              const job=this.owner.job;
              try {
                const item=await this.owner.request('/differences/'+a.difference_id,{});
                if(this.owner.job===job) this.owner.go(item);
              } catch(error) { this.owner.error(error); }
            }
          } else this.schedule();
        };
      }
      if(merge) node.classList.add('is-merged');
      if(hasImages && merge && a && h>45) node.style.border='1px solid #8794a2';
      draw(node,left,top,w,h);
    };
    for(const [r,c,b,d] of data.merges) {
      if(b<y.points.keys().next().value || d<x.points.keys().next().value || y.at(r)>height || x.at(c)>width) continue;
      for(const i of y.points.keys()) if(i>=r && i<=b)
        for(const j of x.points.keys()) if(j>=c && j<=d) covered.add(i+':'+j);
      cell(r,c,x.at(c),y.at(r),x.at(d+1)-x.at(c),y.at(b+1)-y.at(r),true);
    }
    for(const [r,top] of y.points) {
      for(const [c,left] of x.points) if(!covered.has(r+':'+c)) cell(r,c,left,top,column(c),row(r));
      draw(element('div',r+(data.rows[r]?.hidden?' ◌':''),'book__heading'),0,top,42,row(r));
    }
    for(const [c,left] of x.points) draw(element('div',letter(c)+(data.columns[c]?.hidden?' ◌':''),'book__heading'),left,0,column(c),30);
    draw(element('div','','book__heading'),0,0,42,30);
    for(const picture of data.pictures) {
      const [r,c,dy,dx]=picture.from;
      const left=x.at(c)+dx*zoom*fit,top=y.at(r)+dy*zoom*fit,end=picture.to;
      const img=element('img','','book__image');
      img.alt='Рисунок листа';
      img.src=picture.src;
      draw(img,left,top,end?x.at(end[1])+end[3]*zoom*fit-left:picture.width*zoom,end?y.at(end[0])+end[2]*zoom*fit-top:picture.height*zoom);
    }
    if(this.missing && this.row===this.insertionRow) draw(element('div','Здесь нет значения','book__insertion'),42,y.at(this.row),width-42,24);
    this.window.classList.toggle('has-images',hasImages);
    this.window.replaceChildren(fragment);
  }
}
