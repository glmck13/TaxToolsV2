#!/bin/bash

rclone mount TarrantAdvisorsShare: ~/SharePoint/TarrantAdvisorsShare --vfs-cache-mode full --vfs-cache-max-age 24h --dir-cache-time 15m --onedrive-no-versions --daemon
rclone mount Company: ~/SharePoint/Company --vfs-cache-mode full --vfs-cache-max-age 24h --dir-cache-time 15m --onedrive-no-versions --daemon
rclone mount Communication: ~/SharePoint/Communication --vfs-cache-mode full --vfs-cache-max-age 24h --dir-cache-time 15m --onedrive-no-versions --daemon
