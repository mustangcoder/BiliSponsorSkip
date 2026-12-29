const form=document.querySelector('form'), hint=document.querySelector('#message');
form.addEventListener('submit',async e=>{
  e.preventDefault();
  const b=form.querySelector('button'); b.disabled=true; hint.textContent='';
  try{
    const r=await fetch('/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(Object.fromEntries(new FormData(form)))});
    if(r.ok){location.replace('/');return;}
    hint.textContent=r.status===429?'尝试次数过多，请在 3 分钟后再试。':'账号或密码有误。';
  } catch {hint.textContent='暂时无法连接，请重试。';} finally {b.disabled=false;}
});
