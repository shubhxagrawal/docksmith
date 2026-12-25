import express, { Request, Response } from "express";

const app = express();
const port = Number(process.env.PORT ?? 4000);

app.get("/", (_req: Request, res: Response) => {
  res.json({ message: "hello from typescript" });
});

app.listen(port, "0.0.0.0", () => console.log(`listening on ${port}`));
