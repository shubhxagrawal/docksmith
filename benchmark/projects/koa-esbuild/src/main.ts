import Koa from "koa";

const port: number = Number(process.env.PORT || 3500);
const app = new Koa();

app.use(async (ctx) => {
  ctx.body = "hello from koa";
});

app.listen(port, "0.0.0.0");
