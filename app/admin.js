(() => {
  let timer, controller, revision = 0;
  const notice = (text, error=false) => {
    let box = document.getElementById('action-notice');
    if (!box) { box=document.createElement('p'); box.id='action-notice'; document.querySelector('h1').after(box); }
    box.textContent=text; box.style.color=error?'#a21c28':'#21663e';
  };
  async function refresh(url) {
    const current = ++revision;
    if (controller) controller.abort();
    controller = new AbortController();
    try {
      const response=await fetch(url,{signal:controller.signal});
      if (!response.ok) throw new Error('Не удалось обновить список');
      const doc=new DOMParser().parseFromString(await response.text(),'text/html');
      if(current!==revision) return;
      document.getElementById('results').replaceWith(doc.getElementById('results'));
      document.querySelector('.metrics').replaceWith(doc.querySelector('.metrics'));
      history.replaceState(null,'',url);
    } catch(error) { if(error.name!=='AbortError') notice(error.message,true); }
  }
  function search() {
    const form=document.getElementById('search-form'); if(!form) return;
    const url=new URL('/admin',location.origin); url.search=new URLSearchParams(new FormData(form));
    refresh(url);
  }
  document.addEventListener('input',event=>{if(event.target.closest('#search-form')){clearTimeout(timer); timer=setTimeout(search,300);}});
  document.addEventListener('change',event=>{if(event.target.matches('#search-form select')){clearTimeout(timer);search();}});
  document.addEventListener('submit',async event=>{
    const form=event.target;
    if(form.id==='search-form'){event.preventDefault();clearTimeout(timer);search();return;}
    if(form.getAttribute('action')!=='/admin/action')return;
    event.preventDefault(); const buttons=[...form.querySelectorAll('button')];buttons.forEach(b=>b.disabled=true);
    const data=new FormData(form);data.set('return_to',location.pathname+location.search);
    try {
      const response=await fetch('/admin/action',{method:'POST',body:data,headers:{'X-Requested-With':'fetch'}});
      const result=await response.json();if(!response.ok)throw new Error(result.detail||'Не удалось сохранить');
      await refresh(location.href);notice(result.notice);
    }catch(error){notice(error.message,true);}finally{buttons.forEach(b=>b.disabled=false);}
  });
  document.addEventListener('click',event=>{const link=event.target.closest('#results nav a');if(link){event.preventDefault();refresh(link.href);}});
})();
