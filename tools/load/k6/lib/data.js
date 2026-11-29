const questions=JSON.parse(open('/suite/lib/data/questions.json'));
const rows=[...questions.ar,...questions.en,...questions.colloquial];
export function question(i){return rows[i%rows.length];}
export function uuid(){return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g,c=>{const r=Math.random()*16|0;return(c==='x'?r:(r&3|8)).toString(16);});}
