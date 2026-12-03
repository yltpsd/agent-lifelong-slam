// Scoped adapter policy; no business tool selection or expected answer is supplied.
import {appendFileSync,writeFileSync,mkdirSync} from 'node:fs';
import {join} from 'node:path';

export const name='agent-slam-harness-boundary';
export const inject=['tools'];

const names=['get_system_context','find_places','read_place','start_task','get_task','respond_to_task','record_user_report'];
const expected=names.map(name=>'mcp__lifelong_memory__'+name).sort();

export function apply(ctx,config){
  const denied=ctx.tools.schemas().map(tool=>tool.name).filter(name=>!name.startsWith('mcp__lifelong_memory__'));
  ctx.tools.restrict({deny:denied});
  if(config?.readyFile)writeFileSync(config.readyFile,JSON.stringify({preset:config.preset,policy:'seven-tools-v1'}));
  ctx.on('agent/created',async({agent})=>{
    if(!config?.sessionReadyDirectory)return;
    mkdirSync(config.sessionReadyDirectory,{recursive:true});
    const deadline=Date.now()+60000;
    let actual=[];
    while(Date.now()<deadline){
      actual=ctx.tools.schemas(agent).map(tool=>tool.name).sort();
      if(expected.every(name=>actual.includes(name))){
        agent.ctx.tools.restrict({allow:expected});
        actual=ctx.tools.schemas(agent).map(tool=>tool.name).sort();
        break;
      }
      await new Promise(resolve=>setTimeout(resolve,100));
    }
    writeFileSync(join(config.sessionReadyDirectory,agent.session.id+'.json'),JSON.stringify({
      session_id:agent.session.id,tools:actual,ready:JSON.stringify(actual)===JSON.stringify(expected)}));
  });
  ctx.on('agent/pre-step',async(event,next)=>{
    const actual=ctx.tools.schemas(event.agent).map(tool=>tool.name).sort();
    const selection=event.modelSelection||event.agent.model.current();
    const required=config?.requiredModel;
    const modelValid=!required||(selection.provider===required.provider&&selection.model===required.model
      &&(!required.reasoningEffort||selection.reasoningEffort===required.reasoningEffort));
    if(config?.traceFile)appendFileSync(config.traceFile,JSON.stringify({session_id:event.agent.session.id,
      turn:event.turn,step:event.step,model:selection,tools:actual,denied_globals:denied,
      valid:JSON.stringify(actual)===JSON.stringify(expected),model_valid:modelValid})+'\n');
    if(JSON.stringify(actual)!==JSON.stringify(expected))throw Error('Agent SLAM requires exactly its seven MCP tools before model dispatch: '+actual.join(','));
    if(!modelValid)throw Error('Agent SLAM model route differs from the explicitly selected provider/model; refusing dispatch');
    return next();
  });
}
