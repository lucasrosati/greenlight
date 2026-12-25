import fs from "node:fs";
export default () => fs.rmSync(process.env.GREENLIGHT_CONTROL, { recursive: true, force: true });
