import http from 'k6/http';
const base = (__ENV.BASE_URL || 'http://127.0.0.1:18080').replace(/\/$/, '');
function request(method, path, token, endpoint, body, extra = {}) {
  return http.request(method, `${base}/v1/assistant${path}`, body, {headers:{Authorization:`Bearer ${token}`, ...extra}, tags:{endpoint, name: endpoint}, timeout: __ENV.HTTP_TIMEOUT || '60s', redirects: 0});
}
export const client = {
  ask: (t,b) => request('POST','/ask',t,'ask',JSON.stringify(b),{'Content-Type':'application/json'}),
  turn: (t,id) => request('GET',`/turns/${encodeURIComponent(id)}`,t,'turn'),
  turns: (t,c) => request('GET',`/turns${c ? '?course='+encodeURIComponent(c) : ''}`,t,'turns'),
  status: t => request('GET','/status',t,'status'),
  courses: t => request('GET','/courses',t,'courses'),
  lessons: (t,c) => request('GET',`/courses/${encodeURIComponent(c)}/lessons`,t,'lessons'),
  files: (t,c) => request('GET',`/files?course=${encodeURIComponent(c)}`,t,'files'),
  upload: (t,c,id) => request('POST','/files',t,'files_upload',{course:c,request_id:id,file:http.file('k6 local test document','k6.txt','text/plain')}),
  remove: (t,id) => request('DELETE',`/files/${encodeURIComponent(id)}`,t,'files_delete'),
};
