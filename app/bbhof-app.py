#%% Imports
import streamlit as st
import pandas as pd
from utils import check_password
neon = st.connection("neon",type="sql")

#%% Gate
if not check_password():
    st.stop()

#%% Run the App
st.set_page_config(page_title="Baseball Hall of Fame Tracker",layout="wide")

admin_panel = st.Page("pages/admin-panel.py",title="Admin Panel",icon=":material/settings:")
nav = st.navigation([
    admin_panel
])
nav.run()