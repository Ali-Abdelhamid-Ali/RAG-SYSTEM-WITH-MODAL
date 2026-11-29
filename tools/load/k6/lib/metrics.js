import {Trend,Counter,Rate} from 'k6/metrics';
export const journeyTime=new Trend('journey_client_ms',true);
export const serverTime=new Trend('journey_server_ms',true);
export const errors=new Counter('load_errors');
export const serverErrors=new Rate('load_server_errors');
export const offered=new Counter('questions_offered');
export const completed=new Counter('questions_completed');
export const protection=new Counter('protection_responses');
export const timedOut=new Counter('journey_timeouts');
export const placeholders=new Counter('raven_placeholders');
export const coverage=new Counter('route_exercised');
export function serverTiming(d,tags) {
 if (d && d.accepted_at && d.completed_at) {
  const ms=Date.parse(d.completed_at)-Date.parse(d.accepted_at);
  if(Number.isFinite(ms)&&ms>=0)serverTime.add(ms,tags);
 }
}

export const phaseClock=new Trend('phase_clock_ms');
export const journeyTotal=new Trend('journey_total_ms',true);
