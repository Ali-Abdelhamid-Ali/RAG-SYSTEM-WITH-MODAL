export const images=[open('/suite/lib/data/image.png','b'),open('/suite/lib/data/image.jpg','b')];
export const documents=[
 {name:'sample.txt',type:'text/plain',bytes:open('/suite/lib/data/sample.txt','b')},
 {name:'sample.pdf',type:'application/pdf',bytes:open('/suite/lib/data/sample.pdf','b')},
 {name:'sample.docx',type:'application/vnd.openxmlformats-officedocument.wordprocessingml.document',bytes:open('/suite/lib/data/sample.docx','b')},
 {name:'sample.pptx',type:'application/vnd.openxmlformats-officedocument.presentationml.presentation',bytes:open('/suite/lib/data/sample.pptx','b')},
];
function utf8(s){return Array.from(unescape(encodeURIComponent(String(s))),c=>c.charCodeAt(0));}
export function multipart(fields,files) {
 const boundary='load-boundary-'+Math.random().toString(16).slice(2), chunks=[];
 Object.entries(fields).forEach(([key,value])=>(Array.isArray(value)?value:[value]).forEach(v=>chunks.push(utf8(`--${boundary}\r\nContent-Disposition: form-data; name="${key}"\r\n\r\n${v}\r\n`))));
 files.forEach(f=>{chunks.push(utf8(`--${boundary}\r\nContent-Disposition: form-data; name="${f.field}"; filename="${f.name}"\r\nContent-Type: ${f.type}\r\n\r\n`));chunks.push(new Uint8Array(f.bytes));chunks.push(utf8('\r\n'));});
 chunks.push(utf8(`--${boundary}--\r\n`));
 const out=new Uint8Array(chunks.reduce((n,c)=>n+c.length,0));let offset=0;chunks.forEach(c=>{out.set(c,offset);offset+=c.length;});
 return {body:out.buffer,type:'multipart/form-data; boundary='+boundary};
}
