import { defineConfig } from "vite";

// Never replace local preview dist when producing the public closed-beta bundle.
export default defineConfig(({mode})=>({
  build:{outDir:mode==="staging"?"dist-staging":"dist"},
  plugins:mode==="staging"?[{
    name:"freedom-verified-staging-build",
    generateBundle(){
      this.emitFile({type:"asset",fileName:"staging-build.json",
        source:JSON.stringify({mode:"staging",version:1})});
    },
  }]:[],
}));
