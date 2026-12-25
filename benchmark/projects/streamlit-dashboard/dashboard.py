import pandas as pd
import streamlit as st

st.title("Sales")
st.bar_chart(pd.DataFrame({"month": ["Jan", "Feb", "Mar"], "sales": [12, 19, 7]}), x="month", y="sales")
