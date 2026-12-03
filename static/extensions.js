const platformDrafts = {};
let localFiles = [];
const conversionTargets = new Map();
let conversionBusy = false;
function setConversionBusy(busy) {
  conversionBusy = busy;
  ['chooseVideos', 'convertStart', 'conversionBrowse', 'conversionFormat', 'conversionQuality'].forEach(id => { $('#'+id).disabled = busy; });
  $('#conversionQuality').disabled = busy || ['wav','flac'].includes($('#conversionFormat').value);
  $('#conversionOggNotice').classList.toggle('hidden', $('#conversionFormat').value !== 'ogg');
  renderConversionFiles();
}
function renderConversionFiles() {
  const container = $('#conversionFiles');
  container.replaceChildren();
  if (!localFiles.length) container.textContent = 'Ningún archivo seleccionado. Elige audios o videos de tu computadora.';
  for (const path of localFiles) {
    const row = document.createElement('div'); row.className = 'conversion-file';
    const info = document.createElement('div'); info.className = 'conversion-file-info';
    const name = document.createElement('strong'); name.textContent = path.split(/[\\/]/).pop(); name.title = path;
    const destination = document.createElement('small');
    const destinationLabel = document.createElement('span');
    destinationLabel.textContent = conversionTargets.has(path) ? 'Guardar en:' : 'Nombre automático';
    const destinationPath = document.createElement('span'); destinationPath.setAttribute('translate','no');
    destinationPath.textContent = conversionTargets.get(path)?.path || $('#conversionFolder').value;
    destination.append(destinationLabel, document.createTextNode(' · '), destinationPath);
    info.append(name, destination);
    const actions = document.createElement('div'); actions.className = 'conversion-file-actions';
    const save = document.createElement('button'); save.type = 'button'; save.className = 'secondary-button'; save.textContent = 'Guardar como…'; save.disabled = conversionBusy;
    save.onclick = async () => {
      setConversionBusy(true);
      try {
        const selected = await api('/api/conversion-save-path', {method:'POST', body:JSON.stringify({path, format:$('#conversionFormat').value, initial:conversionTargets.get(path)?.folder || $('#conversionFolder').value})});
        if (!selected.cancelled) conversionTargets.set(path, selected);
      } catch(error) { toast('No se pudo elegir el destino', error.message, 'error'); }
      finally { setConversionBusy(false); }
    };
    const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'text-button'; remove.textContent = 'Quitar'; remove.disabled = conversionBusy;
    remove.setAttribute('aria-label', 'Quitar '+name.textContent);
    remove.onclick = () => { localFiles = localFiles.filter(item=>item!==path); conversionTargets.delete(path); renderConversionFiles(); };
    actions.append(save, remove); row.append(info, actions); container.append(row);
  }
}
function syncBatchDestination() {
  $('#batchDestination').value = folderForSource();
  $('#batchDestination').title = $('#batchDestination').value;
  $('#batchConcurrency').textContent = state.settings?.max_concurrent === 0 ? "Sin límite de trabajos simultáneos. El rendimiento depende del equipo." : `Hasta ${state.settings?.max_concurrent || 3} trabajos simultáneos. Cambia este valor en Configuración.`;
}
function resultLine(container, label, message) {
  const line = document.createElement('p');
  const name = document.createElement('span'); name.setAttribute('translate', 'no'); name.textContent = label;
  const detail = document.createElement('span'); detail.textContent = message;
  line.append(name, document.createTextNode(': '), detail);
  $(container).append(line);
}
async function batchDownload() {
  const urls = [...new Set($('#videoUrl').value.trim().split(/\s+/).filter(Boolean))];
  if (!urls.length) return toast('Revisa los enlaces', 'Pega uno o varios enlaces, uno por línea.', 'error');
  const source = state.source;
  const folder = $('#batchDestination').value;
  const mode = $('#batchMode').value;
  const format = $('#batchFormat').value;
  const videoQuality = Number($('#batchVideoQuality').value);
  const audioQuality = $('#batchAudioQuality').value;
  const direct = source === 'youtube';
  const advanced = advancedOptions();
  let browser;
  try { browser = browserForSource(source); }
  catch (error) { toast('Revisa la sesión', error.message, 'error'); return; }
  setDownloadSessionBusy(true);
  $('#analyzeButton').disabled = true;
  $('#batchStart').disabled = true;
  $('#videoUrl').readOnly = true;
  $$('.source-tab').forEach(b=>b.disabled=true);
  $('#pasteButton').disabled = true;
  $('#batchResults').replaceChildren();
  const failed = [];
  try {
    for (const url of urls) {
      try {
        if (sourceForLink(url) !== source) throw new Error('El enlace no corresponde a la plataforma seleccionada.');
        let video = {url, title:url};
        let maximum = videoQuality;
        if (!direct) {
          resultLine('#batchResults', url, 'Analizando…');
          ({video} = await api('/api/analyze', {method:'POST',body:JSON.stringify({url,browser})}));
          const heights = video.video_options.map(o=>Number(o.value)).filter(v=>v>0 && (!videoQuality || v<=videoQuality));
          if (mode !== 'audio' && videoQuality && !heights.length) throw new Error('No hay calidad disponible dentro del máximo elegido.');
          if (videoQuality && heights.length) maximum = Math.max(...heights);
        }
        const quality = mode === 'audio' ? (['mp3','ogg'].includes(format) ? audioQuality : '0') : String(maximum);
        await api('/api/downloads',{method:'POST',body:JSON.stringify({url:video.url, original_url:url, title:video.title, video_id:video.id, thumbnail:video.thumbnail, duration:video.duration, folder, mode, format, quality, browser, advanced, direct})});
        resultLine('#batchResults', video.title, 'Añadido a la cola');
      } catch(error) { failed.push(url); resultLine('#batchResults', url, error.message); }
    }
    platformDrafts[source] = failed.join('\n');
    if (state.source === source) $('#videoUrl').value = platformDrafts[source];
    await loadDownloads();
    if (direct && !failed.length && state.currentPage === 'home') navigate('downloads');
    toast('Lote procesado', `${urls.length-failed.length} añadidos; ${failed.length} pendientes de revisar.`, failed.length?'info':'success');
  } finally { setDownloadSessionBusy(false); $('#analyzeButton').disabled = false; $('#batchStart').disabled = false; $('#videoUrl').readOnly=false; $$('.source-tab').forEach(b=>b.disabled=false); $('#pasteButton').disabled=false; }
}
function initExtensions() {
  syncBatchDestination();
  const batchQuality = () => {
    const audio = $('#batchMode').value === 'audio';
    $('#batchVideoQualityField').classList.toggle('hidden', audio);
    $('#batchAudioQualityField').classList.toggle('hidden', !audio || !['mp3', 'ogg'].includes($('#batchFormat').value));
  };
  const batchFormats=()=>{
    $('#batchFormat').replaceChildren(...formatChoices[$('#batchMode').value].filter(([v])=>v!=='vob').map(([v,l])=>new Option(l,v)));
    batchQuality();
  };
  $('#batchMode').onchange=batchFormats;batchFormats();
  $('#batchFormat').onchange=batchQuality;
  $('#settingsRate').value = state.settings.rate_limit_kbps || 0;
  $('#settingsRetries').value = state.settings.retry_count ?? 5;
  $('#settingsYouTubeConnection').value = state.settings.youtube_connection || 'auto';
  $('#conversionFolder').value = state.settings.conversion_folder || state.settings.default_folder;
  $('#batchStart').onclick = batchDownload;
  $('#batchFolder').onclick = async () => {
    const source = state.source;
    await pickFolder('#batchDestination');
    if (state.source !== source) return syncBatchDestination();
    try {
      const folder = $('#batchDestination').value;
      await api('/api/settings',{method:'PUT',body:JSON.stringify({platform_folders:{[source]:folder}})});
      rememberFolder(source, folder);
    } catch(error) { toast('No se pudo guardar', error.message,'error'); }
  };
  $('#conversionBrowse').onclick = async () => {
    setConversionBusy(true);
    try {
      const folder = await pickFolder('#conversionFolder');
      if (folder) await api('/api/settings', {method:'PUT', body:JSON.stringify({conversion_folder:folder})});
    } catch(error) { toast('No se pudo guardar la carpeta', error.message, 'error'); }
    finally { setConversionBusy(false); }
  };
  $('#conversionFormat').onchange = () => {
    if (conversionTargets.size) toast('Formato actualizado', 'Elige «Guardar como» otra vez para usar nombres personalizados con la nueva extensión.');
    conversionTargets.clear(); setConversionBusy(false);
  };
  $('#chooseVideos').onclick = async () => {
    setConversionBusy(true);
    try {
      const data = await api('/api/local-files',{method:'POST',body:'{}'});
      const paths = typeof data.paths === 'string' ? [data.paths] : data.paths || [];
      if (!paths.length) return;
      const selected = [...new Set(paths)];
      localFiles = selected;
      for (const path of conversionTargets.keys()) if (!localFiles.includes(path)) conversionTargets.delete(path);
    } catch(error) { toast('No se pudo seleccionar',error.message,'error'); }
    finally { setConversionBusy(false); }
  };
  $('#convertStart').onclick = async () => {
    if (!localFiles.length) return toast('Selecciona archivos','Elige los archivos que quieras convertir.','error');
    const paths = [...localFiles];
    const format = $('#conversionFormat').value, quality = $('#conversionQuality').value, folder = $('#conversionFolder').value;
    setConversionBusy(true);
    $('#conversionResults').replaceChildren();
    const failed = [];
    try {
      for (const path of paths) {
        try {
          const target = conversionTargets.get(path);
          await api('/api/convert',{method:'POST',body:JSON.stringify({path,format,quality,folder,save_path:target?.path || '',overwrite:target?.overwrite === true})});
          conversionTargets.delete(path);
          resultLine('#conversionResults',path,'Añadido a la cola');
        } catch(error) { failed.push(path); resultLine('#conversionResults',path,error.message); }
      }
      localFiles=failed;
      await loadDownloads();
    } catch(error) { toast('No se pudo actualizar la cola', error.message, 'error'); }
    finally { setConversionBusy(false); }
  };
  renderConversionFiles();
  $('#historySearch').oninput = filterHistory;
  $('#exportHistory').onclick = () => {
    const quote = value => '"'+String(value ?? '').replace(/^[=+@\-]/,"'$&").replaceAll('"','""')+'"';
    const rows = [['Título','Plataforma','Fecha','Enlace','Archivo'], ...state.history.map(h=>[h.title,h.source,h.downloaded_at,h.url,h.filepath])];
    const blob = new Blob(['\ufeff'+rows.map(r=>r.map(quote).join(';')).join('\r\n')],{type:'text/csv;charset=utf-8'});
    const url = URL.createObjectURL(blob), a=document.createElement('a'); a.href=url; a.download='VideoFlow-historial.csv'; a.click(); setTimeout(()=>URL.revokeObjectURL(url),5000);
  };
  $('#cancelAll').onclick = async () => {
    if (!await confirmAction('Cancelar pendientes','¿Quieres detener todos los trabajos pendientes y activos?')) return;
    try {
      const {collections}=await api('/api/collections');
      for(const job of collections.filter(j=>j.status!=='Cancelado')) await api(`/api/collections/${job.id}/cancel`,{method:'POST',body:'{}'});
      for(const task of state.downloads.filter(t=>!['Completado','Cancelado','Error'].includes(t.status))) await api(`/api/downloads/${task.id}/cancel`,{method:'POST',body:'{}'}); await loadDownloads(); }
    catch(error) { toast('No se pudo cancelar',error.message,'error'); }
  };
  $('#cleanCompleted').onclick = async () => {
    try { for(const task of state.downloads.filter(t=>t.status==='Completado')) await api(`/api/downloads/${task.id}`,{method:'DELETE'}); await loadDownloads(); await loadRemovedDownloads();toast('Descargas retiradas',`Puedes recuperarlas en Retiradas temporalmente durante ${state.settings.removed_retention_days} días.`,'success'); }
    catch(error) { toast('No se pudo limpiar',error.message,'error'); }
  };
}
function filterHistory() {
  const query = $('#historySearch').value.toLocaleLowerCase();
  $$('#historyBody tr').forEach(row=>{row.hidden=!row.textContent.toLocaleLowerCase().includes(query);});
}
