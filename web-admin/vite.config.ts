import { defineConfig } from "vite";

export default defineConfig({
  build: {
    cssCodeSplit: false,
    rollupOptions: {
      output: {
        inlineDynamicImports: true,
        entryFileNames: "assets/main.js",
        assetFileNames: "assets/main[extname]",
      },
    },
  },
});
