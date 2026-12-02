# Quick Start with EMG Fabric Codebase

---

# Quick Git Tutorial for Beginners:
## 1. Installing Git
- You need to have git installed on your laptop in order to work with the repo.
- You can install git here: https://git-scm.com/install

## 2. Cloning the Repo
- Using your terminal (Command Prompt on Windows), navigate to the folder you would like to store the project in.
- e.g. A path for Mac: `/Users/siweidu/Documents/DesignTeam/`. You can navigate to it via `cd <YOUR_PATH>`.
- Then run `git clone https://github.com/BioTronDesignTeam/EMG-Fabric.git`
- Then navigate into the folder via `cd EMG-Fabric`.

## 3. Building your feature
- Always make sure you have the latest main branch. Navicate into the EMG-Fabric folder, and run `git pull`.
- When you build a new feature or do new research work, create your own branch for this. A branch is like a "version" of the main code with your changes.
- Create a branch using: `git branch <YOUR_BRANCH_NAME>`, our naming convention is `<name>/<branch_name>` e.g. `siwei/imu_firmware` or `wallace/workstation_bug_fix`
- Switch to the branch after creating it: `git checkout <YOUR_BRANCH_NAME>`. You can see all branches you can switch to using `git branch`.
- Write your code.

## 4. Commiting to your branch
- Once you have written some code/research, you will want to commit. This basically "adds it to the branch properly".
- Run `git status` and you can see which files you need to commit. If it looks good, you can do `git add .` which adds ALL THE FILES to be ready for commit.
- Actually commiting: run `git commit -m "<COMMIT_MESSAGE>"` where the commit message is just a short description of what the files you are adding.

## 5. Pushing your changes to GitHub
- Once you have committed, your changes are officially added to your branch locally. But you also need to push them to Github so other people can see them on Github.
- You do so via `git push -u origin <YOUR_BRANCH_NAME>`
- Now your branch should be visible on the website.

## 6. Creating a Pull Request (PR)
- Navigate to your branch on Github, and then click collaborate and click `open a pull request`.
- Fill out the title and add a simple description, and click `create pull request`.
- Now your changes are ready to be reviewed and if they are good, merged into the main code!

---
# Resources:
- Git in 100s: https://youtu.be/hwP7WQkmECE
- Git tutorial ~20min: https://www.youtube.com/watch?v=mJ-qvsxPHpY
