/** Team shapes: who works on a task, in what order. Keep in step with src/swarmforge/shapes.py (a test checks). */
export type Shape={id:string;label:string;summary:string;cost:string;projects:boolean};

export const SHAPES:Shape[]=[
  {id:'single',label:'Single agent',summary:'One agent does everything; no tester, reviewer or pull request.',cost:'$',projects:false},
  {id:'solo',label:'Solo',summary:"One strong developer; SwarmForge's test runs are its self-check, with repair rounds and a pull request.",cost:'$',projects:true},
  {id:'reviewed',label:'Reviewed',summary:'One developer plus an independent tester and reviewer.',cost:'$$',projects:true},
  {id:'pair',label:'Pair',summary:'A driver writes the code; a navigator (another model) checks every few steps and can stop bad directions early.',cost:'$$',projects:true},
  {id:'testfirst',label:'Test-first',summary:'The tester writes failing acceptance tests first; developers make them pass and may not change them.',cost:'$$',projects:true},
  {id:'swarm',label:'Swarm',summary:'A planner, parallel developers, a tester and a reviewer.',cost:'$$$',projects:true},
  {id:'architect',label:'Architect + builders',summary:'An architect writes the structure and stubs first; builders fill in the pieces in parallel.',cost:'$$$',projects:true},
  {id:'redteam',label:'Red team',summary:'After the build, a breaker attacks it with edge cases and misuse; the team fixes what breaks.',cost:'$$$',projects:true},
  {id:'tournament',label:'Tournament',summary:'3-5 developers on different models solve it independently; tests and a judge pick the winner.',cost:'$$$',projects:true},
  {id:'army',label:'Army',summary:'Many cheap developers on 10-30 tiny tasks at once, with merges and conflict resolution.',cost:'$$$$',projects:true},
  {id:'ralph',label:'Ralph loop',summary:'One agent in short, fresh passes from a plan it keeps; tests decide which passes stay.',cost:'$',projects:true},
  {id:'ralph-squad',label:'Ralph squad',summary:'Several Ralph loops at once, each owning one part of the plan.',cost:'$$$',projects:true},
  {id:'auto',label:'Auto',summary:'Picks Reviewed or Swarm by the size of the task.',cost:'$-$$$',projects:false},
];
export const shapeById=(id:string)=>SHAPES.find(s=>s.id===id);
