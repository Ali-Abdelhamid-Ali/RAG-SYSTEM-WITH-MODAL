'use strict';
const EVENTS = new Set(['raven_channel_typing','raven_channel_typing_stopped','raven_channel_get_typers','doc_open','doc_close','doc_subscribe','doc_unsubscribe','doctype_subscribe','doctype_unsubscribe']);
module.exports = function personalHandlers(socket) {
  socket.use(async (packet, next) => {
    const [event, ...args] = packet;
    if (!EVENTS.has(event)) return next();
    const typing = event.startsWith('raven_channel_');
    const doctype = typing ? 'Raven Channel' : args[0];
    const name = typing ? args[0] : (args[1] || '');
    if (typeof doctype !== 'string' || typeof name !== 'string' || doctype.length > 140 || name.length > 140) return next(new Error('personal_packet_denied'));
    if (!['Raven Channel','Raven Message','Raven User','Raven Bot','Raven Channel Member','File','Assistant Personal Ownership','Assistant Personal Conversation','Assistant Personal File'].includes(doctype)) return next();
    try {
      const response = await socket.frappe_request('/api/method/raven_chat_bridge.personal_realtime.check_packet', {event,doctype,name,socket_user:socket.user}, {signal:AbortSignal.timeout(1000)});
      if (!response.ok) throw new Error('denied');
      const body = await response.text();
      if (body.length > 1024) throw new Error('denied');
      const data = JSON.parse(body).message;
      if (!data || typeof data.managed !== 'boolean' || typeof data.allowed !== 'boolean') throw new Error('denied');
      if (!data.managed) return next();
      if (!data.allowed) return next(new Error('personal_packet_denied'));
      // Consume managed packets before Raven's listeners. Native doc/open_doc
      // rooms are never an audience for personal data, including stale joins.
      if (typing) {
        socket.data = socket.data || {};
        if (event !== 'raven_channel_get_typers') socket.data.personalTyping = event === 'raven_channel_typing' ? name : null;
        socket.nsp.to('user:' + socket.user).emit('raven_channel_typers', {channel:name,users:socket.data.personalTyping === name ? [socket.user] : []});
      }
    } catch (_) { return next(new Error('personal_packet_denied')); }
  });
};
